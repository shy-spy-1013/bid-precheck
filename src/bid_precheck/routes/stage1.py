"""招标书拆解、人工核对与投标文件目录。写操作统一按项目、版本、要点顺序加锁。"""

from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .. import audit
from ..authz import NOT_FOUND, require_project_role
from ..identity import Identity, current_identity
from ..stage1_extractor import PRICES, _normalized, compute_content_hash, render_outline_docx, render_outline_markdown
from ..stage1_prompts import Category, NonEmpty, Severity
from ..tender_worker import ADDENDUM_FAILED, FAILED, PUBLIC_ERRORS

router = APIRouter(prefix="/api")
Member = Annotated[Identity, Depends(current_identity)]
Version = Annotated[int, Field(strict=True, ge=1)]
Status = Literal["pending", "locked", "deprecated"]
JOB = """id, project_id, batch_id, job_kind, status, pages_total, pages_done, segments_total,
         segments_done, attempt_count, max_attempts, available_at, cost_cny, candidate_bid_deadline,
         result_checkpoint_set_id, result_proposal_id, error_message, created_at, started_at, finished_at, cancel_requested_at"""
SET = """id, project_id, version_no, source_batch_id, status, quote_correction_rules_json,
         tender_switches_json, quote_requirement, locked_by, locked_at, lock_version, created_at"""
CP = """id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary,
        content_hash, source_refs_json, structured_spec_json, status, version"""


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ExtractionInput(Input):
    batch_id: UUID | None = None


class ConfirmDeadline(Input):
    bid_deadline: AwareDatetime


class LockInput(Input):
    expected_lock_version: Version


class QuoteRequirementInput(LockInput):
    quote_requirement: Literal["required", "not_applicable", "unknown"]


class Source(Input):
    doc_id: UUID
    page: int = Field(ge=1, strict=True)
    quote: str = ""
    file_name: str | None = None
    lot_code: NonEmpty | None = None
    is_star_clause: bool | None = None


class EditedSource(Source):
    # 前端可能回传完整出处，修正标记只由服务器管理。
    needs_manual_fix: bool | None = Field(default=None, exclude=True)
    fix_reason: str | None = Field(default=None, exclude=True)


class NewCheckpoint(Input):
    category: Category
    severity: Severity
    summary: NonEmpty
    status: Status = "pending"
    structured_spec_json: dict | None = None
    source_refs_json: list[Source] = Field(default_factory=list)
    lot_code: NonEmpty | None = None
    is_star_clause: bool | None = None


class EditCheckpoint(Input):
    expected_version: Version
    category: Category | None = None
    severity: Severity | None = None
    summary: NonEmpty | None = None
    status: Status | None = None
    structured_spec_json: dict | None = None
    source_refs_json: list[EditedSource] | None = None
    lot_code: NonEmpty | None = None
    is_star_clause: bool | None = None

    @model_validator(mode="after")
    def check_changes(self) -> Self:
        fields = self.model_fields_set - {"expected_version"}
        if not fields or any(getattr(self, k) is None for k in fields):
            raise ValueError("请填写要修改的内容")
        return self


def _project(conn, user, pid, *, write=False):
    require_project_role(conn, user, pid)
    row = conn.execute(
        "SELECT id,name,is_drill,purged_at,bid_deadline,outline_json FROM app.projects "
        "WHERE tenant_id=%s AND id=%s " + ("FOR UPDATE" if write else "FOR SHARE"),
        (user.tenant_id, pid),
    ).fetchone()
    if not row:
        raise HTTPException(404, NOT_FOUND)
    if write and row["purged_at"]:
        raise HTTPException(409, "项目已做结标清理，不能再修改")
    return row


def _record(conn, user, project, target, target_id, before, after, action="edit", reason: str | None = None):
    if not project["is_drill"]:
        audit.write(conn, user, project["id"], target, target_id, action, reason=reason,
                    payload=jsonable_encoder({"before": before, "after": after}))


def _public_job(row):
    if row["error_message"] is not None and row["error_message"] not in PUBLIC_ERRORS:
        row["error_message"] = ADDENDUM_FAILED if row["job_kind"] == "parse_addendum" else FAILED
    row["cost_cny"] = str(row["cost_cny"])
    return row


@router.post("/projects/{project_id}/tender-extractions", status_code=201)
def create_extraction(project_id: UUID, request: Request, user: Member, body: ExtractionInput | None = None) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        project = _project(conn, user, project_id, write=True)
        if project["is_drill"]:
            raise HTTPException(409, "演练项目不能拆解招标文件")
        if conn.execute(
            "SELECT 1 FROM app.checkpoint_sets WHERE tenant_id=%s AND project_id=%s AND status<>'superseded'",
            (tenant, project_id),
        ).fetchone():
            raise HTTPException(409, "项目已有要点表，请在现有版本上核对")
        if conn.execute(
            "SELECT 1 FROM app.tender_jobs WHERE tenant_id=%s AND project_id=%s AND status IN ('queued','running')",
            (tenant, project_id),
        ).fetchone():
            raise HTTPException(409, "该项目已有任务正在处理，请勿重复发起")
        batch = conn.execute(
            """SELECT id FROM app.document_batches WHERE tenant_id=%s AND project_id=%s
               AND batch_type='tender_init' AND status='sealed' AND id=COALESCE(%s::uuid,id)
               ORDER BY batch_no DESC LIMIT 1""", (tenant, project_id, body.batch_id if body else None),
        ).fetchone()
        if not batch:
            raise HTTPException(409, "请先上传并封存本项目的招标文件")
        try:
            row = conn.execute(
                f"""INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
                    VALUES (%s,%s,%s,'extract_tender') RETURNING {JOB}""", (tenant, project_id, batch["id"]),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "这批文件正在拆解，请勿重复发起") from None
        return _public_job(row)


@router.get("/projects/{project_id}/tender-extractions")
def list_extractions(project_id: UUID, request: Request, user: Member) -> list[dict]:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        require_project_role(conn, user, project_id)
        rows = conn.execute(
            f"""SELECT {JOB} FROM app.tender_jobs WHERE tenant_id=%s AND project_id=%s
                AND job_kind='extract_tender' ORDER BY created_at DESC,id DESC""", (user.tenant_id, project_id),
        ).fetchall()
        return [_public_job(row) for row in rows]


def _job(conn, user, job_id, *, kind="extract_tender", cancel=False):
    row = conn.execute(
        f"SELECT {JOB} FROM app.tender_jobs WHERE tenant_id=%s AND id=%s AND job_kind=%s",
        (user.tenant_id, job_id, kind),
    ).fetchone()
    if not row:
        raise HTTPException(404, NOT_FOUND)
    _project(conn, user, row["project_id"], write=cancel)
    return row


@router.get("/tender-extractions/{job_id}")
def get_extraction(job_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _public_job(_job(conn, user, job_id))


@router.post("/tender-extractions/{job_id}/cancel")
def cancel_extraction(job_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _cancel_job(conn, user, job_id, "extract_tender")


def _cancel_job(conn, user, job_id, kind):
    _job(conn, user, job_id, kind=kind, cancel=True)
    row = conn.execute(
        f"""UPDATE app.tender_jobs SET cancel_requested_at=COALESCE(cancel_requested_at,now()),
                   status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
                   finished_at=CASE WHEN status='queued' THEN now() ELSE finished_at END
             WHERE tenant_id=%s AND id=%s AND status IN ('queued','running') RETURNING {JOB}""",
        (user.tenant_id, job_id),
    ).fetchone()
    if not row:
        raise HTTPException(409, "拆解已结束，不能取消")
    return _public_job(row)


@router.post("/projects/{project_id}/bid-deadline/confirm")
def confirm_deadline(project_id: UUID, body: ConfirmDeadline, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project = _project(conn, user, project_id, write=True)
        row = conn.execute(
            "UPDATE app.projects SET bid_deadline=%s WHERE tenant_id=%s AND id=%s RETURNING id,bid_deadline",
            (body.bid_deadline, user.tenant_id, project_id),
        ).fetchone()
        _record(conn, user, project, "project", project_id, {"bid_deadline": project["bid_deadline"]},
                {"bid_deadline": row["bid_deadline"]})
        return row


def _load_set(conn, user, sid, *, mode="draft"):
    args = (user.tenant_id, sid)
    owner = conn.execute("SELECT project_id FROM app.checkpoint_sets WHERE tenant_id=%s AND id=%s", args).fetchone()
    if not owner:
        raise HTTPException(404, NOT_FOUND)
    project = _project(conn, user, owner["project_id"], write=mode != "read")
    row = conn.execute(
        f"SELECT {SET} FROM app.checkpoint_sets WHERE tenant_id=%s AND id=%s "
        + ("FOR SHARE" if mode == "read" else "FOR UPDATE"), args,
    ).fetchone()
    if mode == "draft" and row["status"] != "draft":
        raise HTTPException(409, "只有草稿能修改或锁定，请刷新要点表")
    return project, row


@router.patch("/checkpoint-sets/{checkpoint_set_id}/quote-requirement")
def change_quote_requirement(checkpoint_set_id: UUID, body: QuoteRequirementInput, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project, before = _load_set(conn, user, checkpoint_set_id)
        if before["lock_version"] != body.expected_lock_version:
            raise HTTPException(409, "要点表已被修改，请刷新核对")
        row = conn.execute(
            f"""UPDATE app.checkpoint_sets SET quote_requirement=%s, lock_version=lock_version+1
                WHERE tenant_id=%s AND id=%s RETURNING {SET}""",
            (body.quote_requirement, user.tenant_id, checkpoint_set_id),
        ).fetchone()
        _record(conn, user, project, "checkpoint_set", checkpoint_set_id, before, row)
        return row


@router.get("/checkpoint-sets/{checkpoint_set_id}")
def get_set(checkpoint_set_id: UUID, request: Request, user: Member) -> dict:
    args = (user.tenant_id, checkpoint_set_id)
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        _, row = _load_set(conn, user, checkpoint_set_id, mode="read")
        row["checkpoints"] = conn.execute(
            f"SELECT {CP} FROM app.checkpoints WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY code", args,
        ).fetchall()
        row["lot_limits"] = conn.execute(
            """SELECT id,lot_code,budget_amount,max_ceiling_price,min_abnormal_price,source_doc_id,source_page,unit_price_limits_json
               FROM app.tender_lot_limits WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY lot_code""", args,
        ).fetchall()
        for limit in row["lot_limits"]:
            for key in PRICES:
                if limit[key] is not None:
                    limit[key] = str(limit[key])
        return row


def _prepare(conn, tenant, project, sid, values, old=None):
    old_refs = old["source_refs_json"] if old else []
    refs = values["source_refs_json"]
    if not refs and not project["is_drill"]:
        raise HTTPException(422, "请注明招标文件名称和原文页码")
    first = (old_refs or refs or [{}])[0]
    change_lot = "lot_code" in values
    change_star = "is_star_clause" in values
    lot = values.pop("lot_code", None) or first.get("lot_code") or "DEFAULT"
    star = values.pop("is_star_clause", None)
    if star is None:
        star = first.get("is_star_clause", False)
    if refs:
        docs = conn.execute(
            """SELECT d.id,d.file_name,d.page_count FROM app.documents d JOIN app.document_batches b
               ON b.tenant_id=d.tenant_id AND b.project_id=d.project_id AND b.id=d.batch_id
               WHERE d.tenant_id=%s AND d.project_id=%s AND b.status='sealed'
                 AND b.batch_type IN ('tender_init','addendum')""", (tenant, project["id"]),
        ).fetchall()
        by_id = {str(d["id"]): d for d in docs}
        for i, ref in enumerate(refs):
            doc = by_id.get(str(ref.get("doc_id")))
            if not doc or not 1 <= ref["page"] <= doc["page_count"]:
                raise HTTPException(422, "请核对出处，须为本项目已封存的招标文件或招标变更中的有效页码")
            # 变更前后的出处可能分属不同分包，编辑首条时保留历史出处的元数据。
            prior = old_refs[i] if i < len(old_refs) else {}
            ref.update(doc_id=str(doc["id"]), file_name=doc["file_name"],
                       lot_code=lot if change_lot else prior.get("lot_code", lot),
                       is_star_clause=star if change_star else prior.get("is_star_clause", star))
    limit = conn.execute(
        """SELECT budget_amount,max_ceiling_price,min_abnormal_price FROM app.tender_lot_limits
           WHERE tenant_id=%s AND checkpoint_set_id=%s AND lot_code=%s""", (tenant, sid, lot),
    ).fetchone()
    values["content_hash"] = compute_content_hash(values["category"], values["severity"], values["summary"], limit)
    values["source_refs_json"] = Jsonb(refs)
    values["structured_spec_json"] = Jsonb(values.get("structured_spec_json") or {})


def _evidence(refs):
    return [(r.get("doc_id"), r.get("page"), (r.get("quote") or "").strip()) for r in refs]


def _manual_fix(old, changes, values):
    old_refs = old["source_refs_json"]
    if not old_refs or not old_refs[0].get("needs_manual_fix"):
        return
    updated = any(k in changes and changes[k] != old[k] for k in ("category", "severity", "summary"))
    if "source_refs_json" in changes:
        updated |= _evidence(changes["source_refs_json"]) != _evidence(old_refs)
    if updated:
        for ref in values["source_refs_json"]:
            ref.pop("needs_manual_fix", None)
            ref.pop("fix_reason", None)
    elif changes["status"] == "locked":
        raise HTTPException(409, "该要点标为读取有误或受限价变更影响，请先核对修改并保存后再确认")
    else:
        values["source_refs_json"] = [dict(ref) for ref in old_refs]


def _touch(conn, user, project, sid, before, row):
    row["lock_version"] = conn.execute(
        """UPDATE app.checkpoint_sets SET lock_version=lock_version+1
           WHERE tenant_id=%s AND id=%s RETURNING lock_version""", (user.tenant_id, sid),
    ).fetchone()["lock_version"]
    _record(conn, user, project, "checkpoint", row["id"], before, row)
    return row


@router.post("/checkpoint-sets/{checkpoint_set_id}/checkpoints", status_code=201)
def add_checkpoint(checkpoint_set_id: UUID, body: NewCheckpoint, request: Request, user: Member) -> dict:
    sid, tenant = checkpoint_set_id, user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        project, _ = _load_set(conn, user, sid)
        values = body.model_dump(mode="json")
        _prepare(conn, tenant, project, sid, values)
        number = conn.execute(
            """SELECT COALESCE(max(substring(code from '^CP-([0-9]+)$')::bigint),0)+1 AS n
               FROM app.checkpoints WHERE tenant_id=%s AND checkpoint_set_id=%s""", (tenant, sid),
        ).fetchone()["n"]
        values.update(tenant=tenant, pid=project["id"], sid=sid, lineage=uuid4(),
                      code=f"CP-{number:03d}", drill=project["is_drill"])
        row = conn.execute(
            f"""INSERT INTO app.checkpoints (tenant_id,project_id,checkpoint_set_id,lineage_id,code,
                       category,severity,summary,content_hash,is_drill,source_refs_json,structured_spec_json,status)
                VALUES (%(tenant)s,%(pid)s,%(sid)s,%(lineage)s,%(code)s,%(category)s,%(severity)s,
                        %(summary)s,%(content_hash)s,%(drill)s,%(source_refs_json)s,%(structured_spec_json)s,%(status)s) RETURNING {CP}""",
            values,
        ).fetchone()
        return _touch(conn, user, project, sid, None, row)


@router.patch("/checkpoints/{checkpoint_id}")
def edit_checkpoint(checkpoint_id: UUID, body: EditCheckpoint, request: Request, user: Member) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        parent = conn.execute(
            "SELECT checkpoint_set_id FROM app.checkpoints WHERE tenant_id=%s AND id=%s", (tenant, checkpoint_id),
        ).fetchone()
        if not parent:
            raise HTTPException(404, NOT_FOUND)
        sid = parent["checkpoint_set_id"]
        project, _ = _load_set(conn, user, sid)
        old = conn.execute(
            f"SELECT {CP} FROM app.checkpoints WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant, checkpoint_id),
        ).fetchone()
        if old["version"] != body.expected_version:
            raise HTTPException(409, "他人已修改此条，请刷新后再改")
        changes = body.model_dump(mode="json", exclude_unset=True, exclude={"expected_version"})
        if "status" not in changes:
            changes["status"] = "pending"
        values = jsonable_encoder(old) | changes
        if "structured_spec_json" not in changes:
            spec = old["structured_spec_json"] or {}
            if "summary" in changes and _normalized(values["summary"]) != _normalized(old["summary"]):
                values["structured_spec_json"] = {}
            elif spec.get("scope") == "non_bid_rule" and any(
                k in changes and changes[k] != old[k] for k in ("category", "severity")
            ):
                values["structured_spec_json"] = {k: v for k, v in spec.items() if k != "scope"}
        _manual_fix(old, changes, values)
        _prepare(conn, tenant, project, sid, values, old)
        values.update(tenant=tenant, id=checkpoint_id)
        row = conn.execute(
            f"""UPDATE app.checkpoints SET category=%(category)s,severity=%(severity)s,summary=%(summary)s,
                   content_hash=%(content_hash)s,source_refs_json=%(source_refs_json)s,
                   structured_spec_json=%(structured_spec_json)s,status=%(status)s,
                   version=version+1 WHERE tenant_id=%(tenant)s AND id=%(id)s RETURNING {CP}""", values,
        ).fetchone()
        return _touch(conn, user, project, sid, old, row)


@router.post("/checkpoint-sets/{checkpoint_set_id}/confirm-pending")
def confirm_pending(checkpoint_set_id: UUID, body: LockInput, request: Request, user: Member) -> dict:
    args = (user.tenant_id, checkpoint_set_id)
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project, before = _load_set(conn, user, checkpoint_set_id)
        lock_version = before["lock_version"]
        if lock_version != body.expected_lock_version:
            raise HTTPException(409, "要点表已被修改，请刷新核对后再操作")
        rows = conn.execute(
            """SELECT id, code, source_refs_json FROM app.checkpoints
               WHERE tenant_id=%s AND checkpoint_set_id=%s AND status='pending' ORDER BY code FOR UPDATE""", args,
        ).fetchall()
        skipped, confirmable = [], []
        for row in rows:
            refs = row["source_refs_json"]
            if refs and refs[0].get("needs_manual_fix"):
                skipped.append(row)
            else:
                confirmable.append(row)
        if confirmable:
            ids = [r["id"] for r in confirmable]
            conn.execute(
                """UPDATE app.checkpoints SET status='locked', version=version+1
                   WHERE tenant_id=%s AND checkpoint_set_id=%s AND id = ANY(%s)""", (*args, ids),
            )
            lock_version = conn.execute(
                """UPDATE app.checkpoint_sets SET lock_version=lock_version+1
                   WHERE tenant_id=%s AND id=%s RETURNING lock_version""", args,
            ).fetchone()["lock_version"]
            reason = f"批量确认 {len(confirmable)} 条待确认要点"
            if skipped:
                reason += f"（跳过 {len(skipped)} 条需先编辑修改）"
            _record(
                conn, user, project, "checkpoint_set", checkpoint_set_id,
                {"lock_version": before["lock_version"], "pending_count": len(rows)},
                {"lock_version": lock_version, "batch_confirmed_count": len(confirmable),
                 "confirmed_ids": [str(cid) for cid in ids], "confirmed_codes": [r["code"] for r in confirmable],
                 "skipped_needs_fix_count": len(skipped), "pending_remaining": len(skipped)},
                "edit", reason=reason,
            )
        return {"id": checkpoint_set_id, "checkpoint_set_id": checkpoint_set_id, "lock_version": lock_version,
                "confirmed_count": len(confirmable), "skipped_needs_fix_count": len(skipped),
                "pending_remaining": len(skipped)}


@router.post("/checkpoint-sets/{checkpoint_set_id}/lock")
def lock_set(checkpoint_set_id: UUID, body: LockInput, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project, before = _load_set(conn, user, checkpoint_set_id)
        if before["lock_version"] != body.expected_lock_version:
            raise HTTPException(409, "要点表已被修改，请刷新核对后再锁定")
        try:
            row = conn.execute(
                f"""UPDATE app.checkpoint_sets SET status='locked',locked_by=%s,locked_at=now(),
                    lock_version=lock_version+1 WHERE tenant_id=%s AND id=%s RETURNING {SET}""",
                (user.user_id, user.tenant_id, checkpoint_set_id),
            ).fetchone()
        except psycopg.errors.RaiseException:
            raise HTTPException(409, "请至少保留一条有效要点，并确认所有待确认要点后再锁定") from None
        _record(conn, user, project, "checkpoint_set", checkpoint_set_id, before, row, "lock")
        return row


def _legacy_switches(project):
    outline = project.get("outline_json")
    value = outline.get("tender_switches") if isinstance(outline, dict) else None
    return value if isinstance(value, dict) else {}


@router.post("/checkpoint-sets/{checkpoint_set_id}/copy-draft", status_code=201)
def copy_draft(checkpoint_set_id: UUID, request: Request, user: Member) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        project, old = _load_set(conn, user, checkpoint_set_id, mode="copy")
        if old["status"] not in ("locked", "frozen_unlocked"):
            raise HTTPException(409, "只能从当前已锁定或已用于检查的版本复制草稿")
        conn.execute(
            "UPDATE app.checkpoint_sets SET status='superseded' WHERE tenant_id=%s AND id=%s",
            (tenant, checkpoint_set_id),
        )
        row = conn.execute(
            f"""INSERT INTO app.checkpoint_sets (tenant_id,project_id,source_batch_id,quote_correction_rules_json,tender_switches_json,quote_requirement)
                SELECT tenant_id,project_id,source_batch_id,quote_correction_rules_json,%s,quote_requirement
                FROM app.checkpoint_sets WHERE tenant_id=%s AND id=%s RETURNING {SET}""",
            (Jsonb(old["tender_switches_json"] or _legacy_switches(project)), tenant, checkpoint_set_id),
        ).fetchone()
        for table, fields in [
            ("checkpoints", "project_id,lineage_id,code,category,severity,summary,content_hash,is_drill,source_refs_json,structured_spec_json,status"),
            ("tender_lot_limits", "lot_code,budget_amount,max_ceiling_price,min_abnormal_price,source_doc_id,source_page,unit_price_limits_json"),
        ]:
            conn.execute(
                f"""INSERT INTO app.{table} (tenant_id,checkpoint_set_id,{fields})
                    SELECT tenant_id,%s,{fields} FROM app.{table} WHERE tenant_id=%s AND checkpoint_set_id=%s""",
                (row["id"], tenant, checkpoint_set_id),
            )
        _record(conn, user, project, "checkpoint_set", row["id"], old, row)
        return row


@router.get("/projects/{project_id}/outline")
def get_outline(project_id: UUID, request: Request, user: Member) -> dict | None:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _project(conn, user, project_id)["outline_json"]


@router.get("/projects/{project_id}/outline/export")
def export_outline(project_id: UUID, format: Literal["md", "docx"], request: Request, user: Member) -> Response:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project = _project(conn, user, project_id)
    outline = project["outline_json"]
    if not outline or not outline.get("chapters"):
        raise HTTPException(409, "还没有可导出的投标文件目录")
    if format == "md":
        content = render_outline_markdown(project["name"], outline)
        media = "text/markdown"
    else:
        content = render_outline_docx(project["name"], outline)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="outline.{format}"'})
