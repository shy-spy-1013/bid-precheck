"""交标前检查结果、人工处置和改稿后的两步沿用。"""

from collections import Counter, defaultdict
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import audit
from ..authz import pages_reprocessed, require_project_role
from ..finding_aggregator import LOCATION_FIELDS, aggregate_findings
from ..identity import Identity, current_identity
from ..stage1_extractor import _normalized
from ..stage3_reviewer import manual_scope
from .projects import PURGE_COLUMNS, PURGE_JOIN
from .review_runs import RUN_COLUMNS, _run_payload, attach_execution_receipts

router = APIRouter(prefix="/api")

INVALID_PAGE = "请指认本轮投标文件中已完成读取的有效依据页"
RANK = {"red": 3, "yellow": 2, "need_human": 1}
STATE_FIELDS = ("disposition", "disposition_reason", "override_evidence_refs_json", "version")
STATE_COLUMNS = ", ".join(STATE_FIELDS)


class EvidencePage(BaseModel):
    bid_doc_id: UUID
    bid_page: int = Field(strict=True, ge=1, le=2147483647)


class DispositionChoice(BaseModel):
    disposition: Literal["open", "human_approved", "overruled_false_positive", "need_human_resolved", "fixed"]
    disposition_reason: str | None = None
    override_evidence_refs: list[EvidencePage] | None = None


class Disposition(DispositionChoice):
    expected_version: int = Field(strict=True, ge=1)


class BatchDispositionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    finding_id: UUID
    expected_version: int = Field(strict=True, ge=1)


class BatchDisposition(DispositionChoice):
    model_config = ConfigDict(extra="forbid")
    items: list[BatchDispositionItem] = Field(min_length=1, max_length=100)

    @field_validator("items")
    @classmethod
    def unique_findings(cls, items):
        if len({item.finding_id for item in items}) != len(items):
            raise ValueError("请勿重复选择同一条问题")
        return items


class InheritRequest(BaseModel):
    # 拼错字段不能退化成沿用全部。
    model_config = ConfigDict(extra="forbid")
    finding_ids: list[UUID] | None = None


def _context(conn: Connection, user: Identity, run_id: UUID) -> tuple[dict, dict]:
    # 先锁项目，等待可能正在提交的清理或成员变更，再用新语句核验角色。
    project = conn.execute(
        f"""SELECT p.id,p.name,p.is_drill,p.purged_at,p.bid_deadline,{PURGE_COLUMNS} FROM app.projects p {PURGE_JOIN}
             JOIN app.review_runs r ON r.tenant_id=p.tenant_id AND r.project_id=p.id
             JOIN app.project_members m ON m.tenant_id=p.tenant_id AND m.project_id=p.id
            WHERE p.tenant_id=%s AND r.id=%s AND m.user_id=%s FOR SHARE OF p""",
        (user.tenant_id, run_id, user.user_id),
    ).fetchone()
    if project is None:
        raise HTTPException(404, "检查记录不存在或你不是该项目成员")
    require_project_role(conn, user, project["id"])
    run = conn.execute(
        f"SELECT {RUN_COLUMNS} FROM app.review_runs WHERE tenant_id=%s AND id=%s FOR SHARE",
        (user.tenant_id, run_id),
    ).fetchone()
    return run, project


def _blocked(run: dict, project: dict) -> str | None:
    if project["is_drill"]:
        return "演练结果不构成正式检查，不支持人工处置"
    if project["purged_at"] is not None:
        return "项目已做结标清理，结果仅只读查看"
    if run["status"] != "completed":
        return "检查完成后才能处理问题"
    return None


def _public_findings(rows: list[dict], purged: bool) -> dict:
    counts = dict.fromkeys((*RANK, "check_failed"), 0)
    for row in rows:
        counts["check_failed" if row["finding_type"] == "check_failed" else row["level"]] += 1
        if purged:
            row["checkpoint_snapshot_text"] = row["diff_reason"] = None
            row["evidence_refs_json"] = [
                {k: ref[k] for k in LOCATION_FIELDS if k in ref}
                for ref in row["evidence_refs_json"] if isinstance(ref, dict)
            ]
    return counts


@router.get("/review-runs/{run_id}/results")
def results(run_id: UUID, request: Request, user: Identity = Depends(current_identity)) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        run, project = _context(conn, user, run_id)
        purged = project["purged_at"] is not None
        cp_key = (tenant, run["checkpoint_set_id"])
        batch = run["bid_batch_id"]
        cp_set = conn.execute(
            """SELECT id,version_no,status,quote_correction_rules_json,tender_switches_json,quote_requirement FROM app.checkpoint_sets
                WHERE tenant_id=%s AND id=%s""", cp_key,
        ).fetchone()
        limits = conn.execute(
            """SELECT id,lot_code,budget_amount::text,max_ceiling_price::text,min_abnormal_price::text,
                      source_doc_id,source_page FROM app.tender_lot_limits
                WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY lot_code,id""", cp_key,
        ).fetchall()
        documents = conn.execute(
            """SELECT id,file_name,page_count,uploaded_at FROM app.documents
                WHERE tenant_id=%s AND batch_id=%s ORDER BY uploaded_at,id""", (tenant, batch),
        ).fetchall()
        quotes = [] if purged else conn.execute(
            """SELECT id,run_id,lot_code,source_table_type,row_type,bid_doc_id,page_no,row_no,item_name,
                      unit_price::text,quantity::text,line_total::text,amount_in_words,confidence,extract_status
                 FROM app.quote_items WHERE tenant_id=%s AND run_id=%s
                ORDER BY lot_code,source_table_type,page_no,row_no,id""", (tenant, run_id),
        ).fetchall()
        findings = conn.execute(
            """SELECT f.id,f.run_id,f.checkpoint_id,f.checkpoint_lineage_id,f.checkpoint_snapshot_text,
                      f.finding_type,f.level,f.diff_reason,f.evidence_refs_json,f.override_evidence_refs_json,
                      f.base_fingerprint,f.disposition,f.disposition_reason,f.inherited_from_finding_id,
                      f.version,c.code,c.category,c.severity
                 FROM app.review_findings f
                 LEFT JOIN app.checkpoints c ON c.tenant_id=f.tenant_id AND c.id=f.checkpoint_id
                WHERE f.tenant_id=%s AND f.run_id=%s
                ORDER BY (f.finding_type='check_failed') DESC,
                         CASE f.level WHEN 'red' THEN 1 WHEN 'yellow' THEN 2 ELSE 3 END,c.code,f.id""",
            (tenant, run_id),
        ).fetchall()
        unavailable = run["started_at"] is not None and pages_reprocessed(conn, tenant, batch, run_id)
        attach_execution_receipts(conn, tenant, [run])
        public = _run_payload(run)
        public["findings_summary"] = _public_findings(findings, purged)
    return dict(run=public, execution_receipt=public["execution_receipt"], project=project,
                checkpoint_set=cp_set, lot_limits=limits, bid_documents=documents, quote_items=quotes,
                findings=findings, page_history_unavailable=unavailable, **aggregate_findings(findings, purged=purged))


def _compatible(finding: dict, disposition: str) -> bool:
    if disposition in ("open", "fixed"):
        return True
    manual = finding["finding_type"] == "check_failed" or finding["level"] == "need_human"
    return manual == (disposition == "need_human_resolved")


def _verified_refs(conn: Connection, tenant: UUID, batch: UUID, pages: list[EvidencePage] | None) -> list:
    if not pages:
        raise HTTPException(422, INVALID_PAGE)
    keys = dict.fromkeys((p.bid_doc_id, p.bid_page) for p in pages)
    rows = conn.execute(
        """SELECT p.document_id,p.page_no,p.page_content_sha256
             FROM unnest(%s::uuid[],%s::int[]) AS wanted(doc,page)
             JOIN app.documents d ON d.id=wanted.doc AND d.tenant_id=%s AND d.batch_id=%s
             JOIN app.document_pages p ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                                      AND p.page_no=wanted.page AND p.page_no<=d.page_count
            WHERE p.page_content_sha256 IS NOT NULL""",
        ([d for d, _ in keys], [n for _, n in keys], tenant, batch),
    ).fetchall()
    hashes = {(r["document_id"], r["page_no"]): r["page_content_sha256"] for r in rows}
    if hashes.keys() != keys.keys():
        raise HTTPException(422, INVALID_PAGE)
    return [dict(bid_doc_id=str(d), bid_page=n, page_content_sha256=hashes[d, n]) for d, n in keys]


def _save(conn: Connection, user: Identity, project_id: UUID, finding: dict,
          disposition: str, reason: str | None, refs: list | None, *, source: dict | None = None) -> dict:
    before = {k: finding[k] for k in STATE_FIELDS}
    after = conn.execute(
        f"""UPDATE app.review_findings SET disposition=%s,disposition_reason=%s,
                   override_evidence_refs_json=%s,version=version+1
             WHERE tenant_id=%s AND id=%s RETURNING {STATE_COLUMNS}""",
        (disposition, reason, Jsonb(refs) if refs else None, user.tenant_id, finding["id"]),
    ).fetchone()
    payload = {"before": before, "after": after}
    action = "edit"
    if source:
        action = "inherit"
        payload.update(inherited_from_finding_id=str(source["id"]), source_run_id=str(source["run_id"]))
    elif before["disposition"] != disposition:
        action = {"human_approved": "human_approve", "overruled_false_positive": "override"}.get(disposition, "edit")
    audit.write(conn, user, project_id, "review_finding", finding["id"], action, reason=reason, payload=payload)
    return {"id": finding["id"], **after}


@router.patch("/review-findings/{finding_id}/disposition")
def disposition(finding_id: UUID, body: Disposition, request: Request,
                user: Identity = Depends(current_identity)) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        key = (user.tenant_id, finding_id)
        row = conn.execute("SELECT run_id FROM app.review_findings WHERE tenant_id=%s AND id=%s", key).fetchone()
        if not row:
            raise HTTPException(404, "找不到这条问题")
        run, project = _context(conn, user, row["run_id"])
        if message := _blocked(run, project):
            raise HTTPException(409, message)
        finding = conn.execute(
            f"""SELECT id,level,finding_type,{STATE_COLUMNS} FROM app.review_findings
                 WHERE tenant_id=%s AND id=%s FOR UPDATE""", key,
        ).fetchone()
        if finding["version"] != body.expected_version:
            raise HTTPException(409, "他人已处理此条，请刷新后再试")
        reason, refs = _validate_choice(conn, user, run, [finding], body)
        return _save(conn, user, project["id"], finding, body.disposition, reason, refs)


def _validate_choice(conn, user, run, findings, body: DispositionChoice):
    choice = body.disposition
    if any(not _compatible(f, choice) for f in findings):
        raise HTTPException(422, "请按问题类型选择处理方式，系统未完成核查或待人工确认的问题需人工核对")
    reason = (body.disposition_reason or "").strip() or None
    if choice not in ("open", "fixed") and not reason:
        raise HTTPException(422, "请填写处理理由")
    refs = None
    if choice == "overruled_false_positive":
        refs = _verified_refs(conn, user.tenant_id, run["bid_batch_id"], body.override_evidence_refs)
    return reason, refs


@router.post("/review-runs/{run_id}/findings/batch-disposition")
def batch_disposition(run_id: UUID, body: BatchDisposition, request: Request,
                      user: Identity = Depends(current_identity)) -> dict:
    expected = {item.finding_id: item.expected_version for item in body.items}
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        run, project = _context(conn, user, run_id)
        if message := _blocked(run, project):
            raise HTTPException(409, message)
        findings = conn.execute(
            f"""SELECT id,level,finding_type,{STATE_COLUMNS} FROM app.review_findings
                 WHERE tenant_id=%s AND run_id=%s AND id=ANY(%s::uuid[])
                 ORDER BY id FOR UPDATE""", (user.tenant_id, run_id, sorted(expected)),
        ).fetchall()
        if len(findings) != len(expected):
            raise HTTPException(404, "本轮检查中找不到所选问题")
        if any(f["version"] != expected[f["id"]] for f in findings):
            raise HTTPException(409, "部分记录已被他人处理，本次未保存，请刷新后再试")
        reason, refs = _validate_choice(conn, user, run, findings, body)
        updated = [_save(conn, user, project["id"], f, body.disposition, reason, refs) for f in findings]
        return dict(updated=updated, updated_count=len(updated))


def _effective_spec(row: dict) -> tuple[str, str, str, str] | None:
    if "structured_spec_json" not in row and "summary" not in row:
        return None
    spec = row.get("structured_spec_json") or {}

    def text(key: str, default: str) -> str:
        value = spec.get(key)
        return _normalized(value) if isinstance(value, str) and value.strip() else _normalized(default)

    return (
        text("condition", "无前提"),
        text("requirement", row.get("summary") or ""),
        text("scope", manual_scope(row) or "in_bid"),
        text("proof_required", "none"),
    )


def _match(current: dict, candidates: list[dict], page_hashes: set[str], duplicate: bool) -> tuple[dict | None, str | None]:
    """同一要点可能有多个问题。先按指纹消歧，绝不任取一条互相矛盾的处置。"""
    if current["finding_type"] == "check_failed":
        return None, "系统未完成核查，不能沿用上一轮处理结果"
    fingerprint = current["base_fingerprint"]
    exact = [s for s in candidates if fingerprint and s["base_fingerprint"] == fingerprint]
    pool = exact or candidates
    if all(RANK[current["level"]] > RANK[s["level"]] for s in pool):
        return None, "问题级别升高"
    if not current["content_hash"] or any(s["content_hash"] != current["content_hash"] for s in pool):
        return None, "要点内容变了"
    if any(current.get("tender_switches_json") != s.get("tender_switches_json") for s in pool):
        return None, "项目约定变了，请重新核对"
    effective = _effective_spec(current)
    if any(effective != _effective_spec(s) for s in pool):
        return None, "要点内容变了"
    if not exact:
        return None, "投标文件对应页改过"
    source = exact[0]
    fields = ("level", "finding_type", "disposition", "disposition_reason", "override_evidence_refs_json")
    if duplicate or any(s[k] != source[k] for s in exact[1:] for k in fields):
        return None, "同一要点有多条问题，无法唯一确认处理结果"
    if current["finding_type"] != source["finding_type"] or not _compatible(current, source["disposition"]):
        return None, "问题类型变了"
    if source["disposition"] == "overruled_false_positive":
        refs = source["override_evidence_refs_json"]
        if not refs or any(ref.get("page_content_sha256") not in page_hashes for ref in refs):
            return None, "原判误报依据页已改动"
    return source, None


def _inherit(conn: Connection, user: Identity, run: dict, *, apply: bool,
             selected: set[UUID] | None = None) -> dict:
    if apply and selected == set():
        return dict(applied_count=0, skipped_count=0, applied_finding_ids=[])
    tenant = user.tenant_id
    previous = conn.execute(
        """SELECT id FROM app.review_runs WHERE tenant_id=%s AND project_id=%s
              AND status='completed' AND NOT is_drill AND (submitted_at,id)<(%s,%s)
            ORDER BY submitted_at DESC,id DESC LIMIT 1""",
        (tenant, run["project_id"], run["submitted_at"], run["id"]),
    ).fetchone()
    preview = dict(has_previous_run=bool(previous), previous_run_id=previous["id"] if previous else None,
                   eligible=[], ineligible=[])
    if not previous:
        return preview if not apply else dict(applied_count=0, skipped_count=len(selected or ()), applied_finding_ids=[])

    # 固定从旧轮到新轮的加锁顺序。来源也加共享锁，避免读完后有人撤回。
    query = """
        SELECT f.id,f.run_id,f.checkpoint_lineage_id,f.level,f.finding_type,f.base_fingerprint,
               f.checkpoint_snapshot_text,f.disposition,f.disposition_reason,f.override_evidence_refs_json,
               f.version,c.content_hash,c.code,c.summary,c.structured_spec_json,s.tender_switches_json
          FROM app.review_findings f JOIN app.checkpoints c ON c.tenant_id=f.tenant_id AND c.id=f.checkpoint_id
          JOIN app.checkpoint_sets s ON s.tenant_id=c.tenant_id AND s.id=c.checkpoint_set_id
         WHERE f.tenant_id=%s AND f.run_id=%s AND f.checkpoint_lineage_id IS NOT NULL
    """
    # 定点沿用只锁选中要点的相关行，同要点的其他问题仍用于判断是否存在歧义。
    scope = ()
    if selected is not None:
        query += """ AND f.checkpoint_lineage_id IN (
            SELECT checkpoint_lineage_id FROM app.review_findings
             WHERE tenant_id=%s AND run_id=%s AND id=ANY(%s::uuid[]))"""
        scope = (tenant, run["id"], list(selected))
    old = conn.execute(
        query + " AND f.disposition IN ('human_approved','overruled_false_positive','need_human_resolved')"
        " ORDER BY f.id" + (" FOR SHARE OF f" if apply else ""), (tenant, previous["id"], *scope),
    ).fetchall()
    by_lineage = defaultdict(list)
    for source in old:
        by_lineage[source["checkpoint_lineage_id"]].append(source)
    current = conn.execute(
        query + " AND f.disposition='open' ORDER BY f.id" + (" FOR UPDATE OF f" if apply else ""),
        (tenant, run["id"], *scope),
    ).fetchall()
    counts = Counter((f["checkpoint_lineage_id"], f["base_fingerprint"]) for f in current)
    page_hashes = set()
    if any(s["disposition"] == "overruled_false_positive" for s in old):
        page_hashes = {row["page_content_sha256"] for row in conn.execute(
            """SELECT DISTINCT p.page_content_sha256 FROM app.document_pages p
                 JOIN app.documents d ON d.tenant_id=p.tenant_id AND d.id=p.document_id
                WHERE p.tenant_id=%s AND d.batch_id=%s AND p.page_content_sha256 IS NOT NULL""",
            (tenant, run["bid_batch_id"]),
        )}
    applied = []
    for f in current:
        lineage = f["checkpoint_lineage_id"]
        if lineage not in by_lineage or (selected is not None and f["id"] not in selected):
            continue
        data = dict(finding_id=f["id"], checkpoint_code=f["code"], level=f["level"],
                    finding_type=f["finding_type"], checkpoint_snapshot_text=f["checkpoint_snapshot_text"])
        source, reason = _match(f, by_lineage[lineage], page_hashes, counts[lineage, f["base_fingerprint"]] > 1)
        if not source:
            preview["ineligible"].append(dict(data, reason=reason))
            continue
        refs = source["override_evidence_refs_json"] if source["disposition"] == "overruled_false_positive" else None
        if apply:
            _save(conn, user, run["project_id"], f, source["disposition"], source["disposition_reason"],
                  refs, source=source)
            applied.append(f["id"])
        else:
            preview["eligible"].append(dict(data, source_finding_id=source["id"], disposition=source["disposition"],
                                            disposition_reason=source["disposition_reason"],
                                            override_evidence_refs_json=refs))
    if not apply:
        return preview
    skipped = len(selected) - len(applied) if selected is not None else len(preview["ineligible"])
    return dict(applied_count=len(applied), skipped_count=skipped, applied_finding_ids=applied)


@router.get("/review-runs/{run_id}/inherit-preview")
def inherit_preview(run_id: UUID, request: Request, user: Identity = Depends(current_identity)) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        run, project = _context(conn, user, run_id)
        if _blocked(run, project):
            return dict(has_previous_run=False, previous_run_id=None, eligible=[], ineligible=[])
        return _inherit(conn, user, run, apply=False)


@router.post("/review-runs/{run_id}/inherit")
def inherit(run_id: UUID, request: Request, body: InheritRequest | None = None,
            user: Identity = Depends(current_identity)) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        run, project = _context(conn, user, run_id)
        if message := _blocked(run, project):
            raise HTTPException(409, message)
        selected = set(body.finding_ids) if body and body.finding_ids is not None else None
        return _inherit(conn, user, run, apply=True, selected=selected)
