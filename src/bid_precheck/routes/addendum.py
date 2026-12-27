"""招标变更。解析只产生建议，逐项确认后才在一个事务中切换版本。"""

import re
from datetime import datetime
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, TypeAdapter, ValidationError, model_validator

from .. import audit
from ..authz import NOT_FOUND, require_project_role
from ..stage1_extractor import PRICES, _normalized, compute_content_hash, lot_values
from ..stage1_prompts import NonEmpty, PositiveMoney, TenderSwitchesDraft
from ..tender_worker import BASE_SUPERSEDED, NO_BASE_SET, PROPOSAL_EXISTS
from .stage1 import JOB, SET, Input, Member, _cancel_job, _job, _project, _public_job

router = APIRouter(prefix="/api")
KIND = "parse_addendum"
PROPOSALS = """
    SELECT a.id,a.project_id,a.base_checkpoint_set_id,a.base_lock_version,a.addendum_batch_id,a.status,
           a.created_at,a.confirmed_by,a.confirmed_at,b.addendum_seq,b.official_issued_date,
           s.version_no AS base_version_no,s.status AS base_status,
           COALESCE(jsonb_array_length(a.diff_items_json),0) AS diff_count {extra}
    FROM app.addendum_proposals a
    JOIN app.checkpoint_sets s ON s.tenant_id=a.tenant_id AND s.id=a.base_checkpoint_set_id
    JOIN app.document_batches b ON b.tenant_id=a.tenant_id AND b.id=a.addendum_batch_id
    WHERE a.tenant_id=%s AND a.project_id=%s """
LIMITS = """SELECT lot_code,budget_amount,max_ceiling_price,min_abnormal_price,source_doc_id,source_page,unit_price_limits_json
            FROM app.tender_lot_limits WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY lot_code"""
POINTS = """SELECT lineage_id,code,version,content_hash,category,severity,summary,status,source_refs_json,structured_spec_json
            FROM app.checkpoints WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY code"""
FIX_REASON = "招标变更读取有误，请核对变更原文并修改后确认"
PRICE_REASON = "分包限价已变更，请核对本条摘要中的金额数字"


class Start(Input):
    batch_id: UUID


class Correction(Input):
    lot_code: NonEmpty
    budget_amount_yuan: PositiveMoney | None = None
    max_ceiling_price_yuan: PositiveMoney | None = None
    min_abnormal_price_yuan: PositiveMoney | None = None

    @model_validator(mode="after")
    def prices(self) -> Self:
        effective_high = self.max_ceiling_price_yuan or self.budget_amount_yuan
        if effective_high is None:
            raise ValueError("预算和最高限价至少填一项")
        if self.min_abnormal_price_yuan is not None and self.min_abnormal_price_yuan >= effective_high:
            raise ValueError("异常低价线必须低于最高限价")
        self.max_ceiling_price_yuan = effective_high
        return self


class Decision(Input):
    item_id: NonEmpty
    decision: Literal["accept", "reject", "parse_error"]
    corrected_bid_deadline: AwareDatetime | None = None
    corrected_lot_limit: Correction | None = None
    corrected_tender_switches: TenderSwitchesDraft | None = None


class Apply(Input):
    decisions: list[Decision]


def _formal(conn, user, pid):
    project = _project(conn, user, pid, write=True)
    if project["is_drill"]:
        raise HTTPException(409, "演练项目不能处理招标变更")
    return project


@router.post("/projects/{project_id}/addendum-proposals", status_code=201)
def create_proposal(project_id: UUID, body: Start, request: Request, user: Member) -> dict:
    tenant = user.tenant_id
    args = tenant, project_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        _formal(conn, user, project_id)
        if not conn.execute(
            "SELECT 1 FROM app.checkpoint_sets WHERE tenant_id=%s AND project_id=%s AND status<>'superseded'", args,
        ).fetchone():
            raise HTTPException(409, NO_BASE_SET)
        if not conn.execute(
            """SELECT 1 FROM app.document_batches WHERE tenant_id=%s AND project_id=%s AND id=%s
               AND batch_type='addendum' AND status='sealed'""", (*args, body.batch_id),
        ).fetchone():
            raise HTTPException(409, "请先上传并封存本项目的招标变更文件")
        if conn.execute(
            """SELECT 1 FROM app.addendum_proposals WHERE tenant_id=%s AND addendum_batch_id=%s
               AND status<>'rejected'""", (tenant, body.batch_id),
        ).fetchone():
            raise HTTPException(409, PROPOSAL_EXISTS)
        if conn.execute(
            "SELECT 1 FROM app.tender_jobs WHERE tenant_id=%s AND project_id=%s AND status IN ('queued','running')",
            args,
        ).fetchone():
            raise HTTPException(409, "该项目已有任务正在处理，请勿重复发起")
        try:
            return _public_job(conn.execute(
                f"""INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
                    VALUES (%s,%s,%s,%s) RETURNING {JOB}""", (*args, body.batch_id, KIND),
            ).fetchone())
        except UniqueViolation:
            raise HTTPException(409, "这份招标变更正在解析，请勿重复发起") from None


@router.get("/projects/{project_id}/addendum-jobs")
def list_jobs(project_id: UUID, request: Request, user: Member) -> list[dict]:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        require_project_role(conn, user, project_id)
        rows = conn.execute(
            f"""SELECT {JOB} FROM app.tender_jobs WHERE tenant_id=%s AND project_id=%s AND job_kind=%s
                ORDER BY created_at DESC,id DESC""", (user.tenant_id, project_id, KIND),
        ).fetchall()
        return [_public_job(row) for row in rows]


@router.get("/addendum-jobs/{job_id}")
def get_job(job_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _public_job(_job(conn, user, job_id, kind=KIND))


@router.post("/addendum-jobs/{job_id}/cancel")
def cancel_job(job_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _cancel_job(conn, user, job_id, KIND)


@router.get("/projects/{project_id}/addendum-proposals")
def list_proposals(project_id: UUID, request: Request, user: Member) -> list[dict]:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        require_project_role(conn, user, project_id)
        return conn.execute(
            PROPOSALS.format(extra="") + "ORDER BY a.created_at DESC,a.id DESC", (user.tenant_id, project_id),
        ).fetchall()


def _proposal(conn, user, proposal_id, *, write=False):
    args = user.tenant_id, proposal_id
    owner = conn.execute(
        "SELECT project_id FROM app.addendum_proposals WHERE tenant_id=%s AND id=%s", args,
    ).fetchone()
    if not owner:
        raise HTTPException(404, NOT_FOUND)
    pid = owner["project_id"]
    project = _formal(conn, user, pid) if write else _project(conn, user, pid)
    row = conn.execute(
        PROPOSALS.format(extra=",a.diff_items_json") + "AND a.id=%s" + (" FOR UPDATE OF a" if write else ""),
        (user.tenant_id, pid, proposal_id),
    ).fetchone()
    if write and row["status"] != "pending_confirm":
        raise HTTPException(409, "该招标变更已处理或尚未解析完成，请刷新")
    row["current_bid_deadline"] = project["bid_deadline"]
    return row


def _lot(cp):
    return (cp["source_refs_json"] or [{}])[0].get("lot_code") or "DEFAULT"


@router.get("/addendum-proposals/{proposal_id}")
def get_proposal(proposal_id: UUID, request: Request, user: Member) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        row = _proposal(conn, user, proposal_id)
        args = tenant, row["base_checkpoint_set_id"]
        row["addendum_documents"] = conn.execute(
            """SELECT id,file_name,page_count,uploaded_at FROM app.documents
               WHERE tenant_id=%s AND project_id=%s AND batch_id=%s ORDER BY uploaded_at,id""",
            (tenant, row["project_id"], row["addendum_batch_id"]),
        ).fetchall()
        row["base_lot_limits"] = conn.execute(LIMITS, args).fetchall()
        for limit in row["base_lot_limits"]:
            for key in PRICES:
                if limit[key] is not None:
                    limit[key] = str(limit[key])
        involved = {d.get("lineage_id") for d in row["diff_items_json"] or []}
        row["base_checkpoints_by_lineage"] = {
            str(cp["lineage_id"]): dict(cp, lot_code=_lot(cp))
            for cp in conn.execute(POINTS, args) if str(cp["lineage_id"]) in involved
        }
        return row


def _decide(items, choices):
    by_id = {d.item_id: d for d in choices}
    if len(by_id) != len(choices) or len(items) != len(choices) or set(by_id) != {d["item_id"] for d in items}:
        raise HTTPException(422, "请为每条变更选择一次处理方式")
    deadline = None
    changes = {}
    switch_changes = {}
    for item in items:
        choice = by_id[item["item_id"]]
        item["user_decision"] = choice.decision
        if choice.decision == "reject" or item["kind"] != "project_info":
            continue
        correction = choice.decision == "parse_error"
        if item["field"] == "tender_switches":
            try:
                value = choice.corrected_tender_switches if correction else TenderSwitchesDraft.model_validate(item["new_value"])
            except ValidationError:
                raise HTTPException(422, "请核对项目约定后重新填写") from None
            patch = value.model_dump(exclude_unset=True) if value else {}
            if not patch.keys() - {"evidence_summary"}:
                raise HTTPException(422, "请手填正确的项目约定")
            if any(k != "evidence_summary" and k in switch_changes and switch_changes[k] != v
                   for k, v in patch.items()):
                raise HTTPException(422, "同一项目约定有不同的变更，请核对后选择")
            if correction:
                item["corrected_tender_switches"] = patch
            switch_changes.update(patch)
        elif item["field"] == "bid_deadline":
            if correction:
                deadline = choice.corrected_bid_deadline
                if not deadline:
                    raise HTTPException(422, "请手填正确的截标时间")
                item["corrected_bid_deadline"] = deadline.isoformat()
            else:
                try:
                    deadline = TypeAdapter(AwareDatetime).validate_python(item["new_value"].get("iso_datetime"))
                except ValidationError:
                    raise HTTPException(422, "截标时间不明确，请改选「读取有误」并手填") from None
        else:
            if correction:
                if not choice.corrected_lot_limit:
                    raise HTTPException(422, "请手填正确的分包预算或最高限价")
                value = item["corrected_lot_limit"] = lot_values(choice.corrected_lot_limit.model_dump())
            else:
                value = item["new_value"]
            code = value["lot_code"]
            if code in changes:
                raise HTTPException(422, "同一分包只能采纳一组限价，请核对分包")
            prices = {k: Decimal(value[k + "_yuan"]) if value.get(k + "_yuan") else None for k in PRICES}
            # 旧提案可能只保存了预算，采纳时也要校验实际生效的限价。
            high = prices["max_ceiling_price"] or prices["budget_amount"]
            low = prices["min_abnormal_price"]
            if low is not None and high is not None and low >= high:
                raise HTTPException(422, "异常低价线必须低于最高限价")
            prices["max_ceiling_price"] = high
            changes[code] = dict(lot_code=code, source_doc_id=item["source_doc_id"],
                                 source_page=item["source_page"], **prices)
    return deadline, changes, switch_changes


def _revised_points(points, items, limits, changed):
    by_lineage = {str(cp["lineage_id"]): cp for cp in points}
    number = max((int(m[1]) for cp in points if (m := re.fullmatch(r"CP-([0-9]+)", cp["code"]))), default=0)
    handled = set()
    for item in items:
        if item["kind"] != "checkpoint":
            continue
        lid, action, decision = item["lineage_id"], item["action"], item["user_decision"]
        cp = by_lineage.get(lid)
        if action != "add" and (not cp or cp["status"] == "deprecated"):
            raise HTTPException(409, "原要点已不存在或已作废，请重新解析招标变更")
        if decision == "reject":
            continue
        handled.add(lid)
        if action == "add":
            number += 1
            cp = by_lineage[lid] = dict(lineage_id=lid, code=f"CP-{number:03d}", source_refs_json=[])
        original = cp["source_refs_json"]
        if action == "add" or (action == "modify" and decision == "accept"):
            cp.update({k: item[k] for k in ("category", "severity", "summary")})
            cp["structured_spec_json"] = {}
            lot = item.get("lot_code") or _lot(cp)
            star = item.get("is_star_clause", False)
        else:
            lot = _lot(cp)
            star = (original or [{}])[0].get("is_star_clause", False)
        refs = [dict(r, lot_code=lot, is_star_clause=star) for r in item["source_refs"]]
        if action == "deprecate" and decision == "accept":
            cp.update(status="deprecated", source_refs_json=original + refs)
            continue
        cp.update(status="locked", source_refs_json=refs + original)
        for ref in cp["source_refs_json"]:
            ref.pop("needs_manual_fix", None)
            ref.pop("fix_reason", None)
        if decision == "parse_error":
            cp["status"] = "pending"
            refs[0].update(needs_manual_fix=True, fix_reason=FIX_REASON)

    for lid, cp in by_lineage.items():
        lot = _normalized(_lot(cp))
        if (lid not in handled and cp["category"] == "报价与限价" and cp["status"] != "deprecated"
                and lot in changed):
            cp["status"] = "pending"
            cp["source_refs_json"][0].update(needs_manual_fix=True, fix_reason=PRICE_REASON)
        cp["content_hash"] = compute_content_hash(cp["category"], cp["severity"], cp["summary"], limits.get(lot))
    return list(by_lineage.values())


class BaseConflict(Exception):
    def __init__(self, conflicts):
        self.conflicts = conflicts


def _check_baseline(proposal, base, points, limits):
    conflicts = []
    version = proposal.get("base_lock_version")
    if version is not None and version != base["lock_version"]:
        conflicts.append(dict(item_id=str(proposal["base_checkpoint_set_id"]), kind="checkpoint_set",
                              field="lock_version", expected=version, current=base["lock_version"]))
    indexed = {str(cp["lineage_id"]): cp for cp in points}
    for item in proposal["diff_items_json"]:
        if item["kind"] == "checkpoint":
            if item["action"] == "add":
                continue
            cp = indexed.get(item["lineage_id"])
            keys = ["version", "content_hash", "summary"]
            keys.extend(k for k in ("category", "severity") if "base_" + k in item)
            expected = {k: item.get("base_" + k) for k in keys}
            current = {k: cp[k] for k in keys} if cp else None
            # 旧建议缺失原始版本时，不能用当前内容冒充生成建议时的基线。
            if not cp or expected != current or cp["status"] == "deprecated":
                conflicts.append(dict(item_id=item["item_id"], kind="checkpoint",
                                      code=cp["code"] if cp else item.get("base_code"),
                                      expected=expected, current=current))
            continue
        field = item["field"]
        expected = item["old_value"]
        if field == "bid_deadline":
            deadline = proposal["current_bid_deadline"]
            if (datetime.fromisoformat(expected) if expected else None) == deadline:
                continue
            current = deadline.isoformat() if deadline else None
        elif field == "tender_switches":
            current = {k: base["switches"].get(k, "unknown") for k in item["new_value"]}
        else:
            limit = limits.get(_normalized(item["new_value"]["lot_code"]))
            current = lot_values(limit) if limit else None
        if expected != current:
            conflicts.append(dict(item_id=item["item_id"], kind="project_info", field=field,
                                  expected=expected, current=current))
    if conflicts:
        raise BaseConflict(conflicts)


def _new_set(conn, tenant, proposal, changes, switch_changes):
    pid, sid = proposal["project_id"], proposal["base_checkpoint_set_id"]
    args = tenant, sid
    base = conn.execute(
        """SELECT s.lock_version,s.quote_correction_rules_json,s.quote_requirement,
                  COALESCE(NULLIF(s.tender_switches_json,'{}'),
                           CASE WHEN jsonb_typeof(p.outline_json->'tender_switches')='object'
                                THEN p.outline_json->'tender_switches' END,'{}') AS switches
           FROM app.checkpoint_sets s JOIN app.projects p ON p.tenant_id=s.tenant_id AND p.id=s.project_id
           WHERE s.tenant_id=%s AND s.id=%s AND s.project_id=%s AND s.status<>'superseded' FOR UPDATE OF s""", (*args, pid),
    ).fetchone()
    if not base:
        raise HTTPException(409, BASE_SUPERSEDED)
    limits = {_normalized(row["lot_code"]): row for row in conn.execute(LIMITS, args)}
    points = conn.execute(POINTS, args).fetchall()
    _check_baseline(proposal, base, points, limits)
    changed = {code for code, limit in changes.items()
               if any(limits.get(code, {}).get(k) != limit[k] for k in PRICES)}
    # 变更只覆盖整包金额和出处，分项单价始终取自原版本。
    for code, change in changes.items():
        limits[code] = dict(change, unit_price_limits_json=limits.get(code, {}).get("unit_price_limits_json", []))
    points = _revised_points(points, proposal["diff_items_json"], limits, changed)
    conn.execute("UPDATE app.checkpoint_sets SET status='superseded' WHERE tenant_id=%s AND id=%s", args)
    new = conn.execute(
        f"""INSERT INTO app.checkpoint_sets (tenant_id,project_id,source_batch_id,quote_correction_rules_json,
            tender_switches_json,quote_requirement) VALUES (%s,%s,%s,%s,%s,%s) RETURNING {SET}""",
        (tenant, pid, proposal["addendum_batch_id"], Jsonb(base["quote_correction_rules_json"]),
         Jsonb({**base["switches"], **switch_changes}), base["quote_requirement"]),
    ).fetchone()
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO app.tender_lot_limits (tenant_id,checkpoint_set_id,lot_code,budget_amount,
               max_ceiling_price,min_abnormal_price,source_doc_id,source_page,unit_price_limits_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [(tenant, new["id"], row["lot_code"], *(row[k] for k in PRICES), row["source_doc_id"],
              row["source_page"], Jsonb(row["unit_price_limits_json"]))
             for row in limits.values()],
        )
        cur.executemany(
            """INSERT INTO app.checkpoints (tenant_id,project_id,checkpoint_set_id,lineage_id,code,
               category,severity,summary,content_hash,source_refs_json,structured_spec_json,status,is_drill)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,false)""",
            [(tenant, pid, new["id"], cp["lineage_id"], cp["code"], cp["category"], cp["severity"], cp["summary"],
              cp["content_hash"], Jsonb(cp["source_refs_json"]), Jsonb(cp["structured_spec_json"]), cp["status"]) for cp in points],
        )
    return new


@router.post("/addendum-proposals/{proposal_id}/apply")
def apply_proposal(proposal_id: UUID, body: Apply, request: Request, user: Member) -> dict:
    tenant = user.tenant_id
    with request.app.state.db.tenant_tx(tenant) as conn:
        proposal = _proposal(conn, user, proposal_id, write=True)
        pid = proposal["project_id"]
        items = proposal["diff_items_json"]
        deadline, changes, switch_changes = _decide(items, body.decisions)
        try:
            new = _new_set(conn, tenant, proposal, changes, switch_changes)
        except BaseConflict as exc:
            return JSONResponse(status_code=409, content={
                "detail": "基础要点表已被修改，请刷新核对冲突后再采纳", "conflicts": exc.conflicts,
            })
        if deadline:
            deadline = conn.execute(
                "UPDATE app.projects SET bid_deadline=%s WHERE tenant_id=%s AND id=%s RETURNING bid_deadline",
                (deadline, tenant, pid),
            ).fetchone()["bid_deadline"]
        else:
            deadline = proposal["current_bid_deadline"]
        conn.execute(
            """UPDATE app.addendum_proposals SET status='applied',confirmed_by=%s,confirmed_at=now(),diff_items_json=%s
               WHERE tenant_id=%s AND id=%s""", (user.user_id, Jsonb(items), tenant, proposal_id),
        )
        result = dict(proposal_id=proposal_id, status="applied", checkpoint_set=new, bid_deadline=deadline)
        audit.write(conn, user, pid, "addendum_proposal", proposal_id, "addendum_sync",
                    payload=jsonable_encoder(dict(base_checkpoint_set_id=proposal["base_checkpoint_set_id"],
                                                  previous_deadline=proposal["current_bid_deadline"],
                                                  diff_items=items, **result)))
        return result


@router.post("/addendum-proposals/{proposal_id}/reject")
def reject_proposal(proposal_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        proposal = _proposal(conn, user, proposal_id, write=True)
        conn.execute(
            """UPDATE app.addendum_proposals SET status='rejected',confirmed_by=%s,confirmed_at=now()
               WHERE tenant_id=%s AND id=%s""", (user.user_id, user.tenant_id, proposal_id),
        )
        audit.write(conn, user, proposal["project_id"], "addendum_proposal", proposal_id, "edit",
                    reason="驳回招标变更建议")
        return dict(proposal_id=proposal_id, status="rejected")
