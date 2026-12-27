"""交标前检查（review_runs）Web 接口（F3）。

流程：
1. Web 发起检查（POST /api/projects/{id}/review-runs）：在同一短事务里校验项目/批次/要点表状态、
   防双击重复、自动冻结草稿要点表，并写入 1 条 prepare_run 启动任务后立即返回。
2. 后台 Worker 接手推进：prepare_run → parse_page → check_checkpoint + check_quotes → completed/cancelled/failed。
3. Web 查实时进度（GET /api/review-runs/{id}）或申请协作取消（POST /api/review-runs/{id}/cancel）。
"""

from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import audit
from ..authz import load_review_run, pages_reprocessed, require_project_role
from ..identity import Identity, current_identity
from ..page_errors import public_page_error
from ..stage3_reviewer import manual_scope

router = APIRouter(prefix="/api")

RUN_COLUMNS = (
    "id, project_id, is_drill, checkpoint_set_id, checkpoint_set_was_locked_at_submit, "
    "bid_batch_id, entry_mode, status, submitted_at, started_at, finished_at, cancel_requested_at, cost_cny"
)


class NewReviewRun(BaseModel):
    bid_batch_id: UUID
    checkpoint_set_id: UUID
    entry_mode: Literal["formal", "skip_stage1", "drill"]


def attach_execution_receipts(conn, tenant, runs):
    """任务成功只说明已写回，还需排除自检、不适用和写回的核查失败。"""
    if not runs:
        return
    ids = [r["id"] for r in runs]
    receipts = {}
    for row in conn.execute(
        """SELECT r.id,s.quote_requirement,j.status,p.purged_at,
               EXISTS (SELECT 1 FROM app.tender_lot_limits l WHERE l.tenant_id=s.tenant_id
                 AND l.checkpoint_set_id=s.id AND (COALESCE(l.max_ceiling_price,l.budget_amount,l.min_abnormal_price)
                 IS NOT NULL OR jsonb_array_length(l.unit_price_limits_json)>0)) AS limited,
               EXISTS (SELECT 1 FROM app.review_findings f WHERE f.tenant_id=r.tenant_id AND f.run_id=r.id
                       AND f.checkpoint_id IS NULL AND f.finding_type='check_failed') AS failed,
               q.items,q.has_summary
             FROM app.review_runs r JOIN app.checkpoint_sets s ON s.tenant_id=r.tenant_id AND s.id=r.checkpoint_set_id
             JOIN app.projects p ON p.tenant_id=r.tenant_id AND p.id=r.project_id
             LEFT JOIN app.review_jobs j ON j.tenant_id=r.tenant_id AND j.run_id=r.id AND j.job_type='check_quotes'
             CROSS JOIN LATERAL (
               SELECT count(*) AS items, bool_or(source_table_type='bid_summary'
                      AND row_type IN ('grand_total','lot_total') AND extract_status='ok') AS has_summary
                 FROM app.quote_items WHERE tenant_id=r.tenant_id AND run_id=r.id
             ) q WHERE r.tenant_id=%s AND r.id=ANY(%s::uuid[])""", (tenant, ids),
    ):
        status = row["status"] or "not_queued"
        if row["failed"]:
            status = "failed"
        elif status == "succeeded":
            if row["quote_requirement"] == "not_applicable" and not row["limited"] and not row["items"]:
                status = "not_applicable"
            # 结标清理会删除报价行。历史核查是否失败仍以任务及保留的全局问题为准。
            elif not row["has_summary"] and row["purged_at"] is None:
                status = "failed"
        receipts[row["id"]] = dict(
            checkpoints_total=0, checkpoints_checked=0, checkpoints_failed=0,
            checkpoints_manual_checklist=0, checkpoints_not_applicable=0,
            quotes_status=status, quotes_requirement=row["quote_requirement"], quotes_items_count=row["items"],
        )
    for cp in conn.execute(
        """SELECT r.id,c.summary,c.structured_spec_json,j.status,
               EXISTS (SELECT 1 FROM app.review_findings f WHERE f.tenant_id=r.tenant_id AND f.run_id=r.id
                        AND f.checkpoint_id=c.id AND f.finding_type='check_failed') AS failed
           FROM app.review_runs r JOIN app.checkpoints c ON c.tenant_id=r.tenant_id AND c.checkpoint_set_id=r.checkpoint_set_id
           LEFT JOIN app.review_jobs j ON j.tenant_id=r.tenant_id AND j.run_id=r.id
                AND j.job_type='check_checkpoint' AND j.target_id=c.id
           WHERE r.tenant_id=%s AND r.id=ANY(%s::uuid[]) AND c.status<>'deprecated'""", (tenant, ids),
    ):
        receipt = receipts[cp["id"]]
        receipt["checkpoints_total"] += 1
        if cp["failed"] or cp["status"] == "failed":
            receipt["checkpoints_failed"] += 1
        elif (cp["structured_spec_json"] or {}).get("scope") == "non_bid_rule":
            receipt["checkpoints_not_applicable"] += 1
        elif manual_scope(cp):
            receipt["checkpoints_manual_checklist"] += 1
        elif cp["status"] == "succeeded":
            receipt["checkpoints_checked"] += 1
    for run in runs:
        r = run["execution_receipt"] = receipts[run["id"]]
        r["zero_executed"] = not r["checkpoints_checked"] and r["quotes_status"] != "succeeded"
        covered = r["checkpoints_checked"] + r["checkpoints_not_applicable"] + r["checkpoints_manual_checklist"]
        r["incomplete_check"] = (covered < r["checkpoints_total"] or r["zero_executed"]
                                 or r["quotes_status"] not in ("succeeded", "not_applicable"))


def _run_payload(row: dict) -> dict:
    return {
        "id": row["id"],
        "execution_receipt": row["execution_receipt"],
        "project_id": row["project_id"],
        "is_drill": row["is_drill"],
        "checkpoint_set_id": row["checkpoint_set_id"],
        "checkpoint_set_was_locked_at_submit": row["checkpoint_set_was_locked_at_submit"],
        "bid_batch_id": row["bid_batch_id"],
        "entry_mode": row["entry_mode"],
        "status": row["status"],
        "submitted_at": row["submitted_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "cancel_requested_at": row["cancel_requested_at"],
        "cost_cny": str(row["cost_cny"]) if row["cost_cny"] is not None else None,
    }


@router.post("/projects/{project_id}/review-runs", status_code=201)
def create_review_run(
    project_id: UUID,
    body: NewReviewRun,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict:
    """发起一次交标前检查，写入 1 条 prepare_run 启动任务后立即返回。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        project = conn.execute(
            "SELECT is_drill, purged_at FROM app.projects WHERE tenant_id = %s AND id = %s FOR SHARE",
            (identity.tenant_id, project_id),
        ).fetchone()
        if project["purged_at"] is not None:
            raise HTTPException(409, "项目已做结标清理，不能再发起检查")
        if (body.entry_mode == "drill") != project["is_drill"]:
            if project["is_drill"]:
                raise HTTPException(409, "演练项目只能发起演练检查")
            raise HTTPException(409, "正式项目不能发起演练检查")

        batch = conn.execute(
            "SELECT id, batch_type, status FROM app.document_batches "
            "WHERE tenant_id = %s AND project_id = %s AND id = %s",
            (identity.tenant_id, project_id, body.bid_batch_id),
        ).fetchone()
        if batch is None:
            raise HTTPException(404, "找不到这批投标文件")
        if batch["batch_type"] != "bid" or batch["status"] != "sealed":
            raise HTTPException(409, "只能对已封存的投标文件发起检查")

        # 锁住要点表这一行，避免同时有人在锁定或切换版本
        cp_set = conn.execute(
            "SELECT id, status FROM app.checkpoint_sets "
            "WHERE tenant_id = %s AND project_id = %s AND id = %s FOR UPDATE",
            (identity.tenant_id, project_id, body.checkpoint_set_id),
        ).fetchone()
        if cp_set is None:
            raise HTTPException(404, "找不到这个要点表版本")
        if cp_set["status"] == "superseded":
            raise HTTPException(409, "这个要点表版本已被新版本取代，请用当前版本发起检查")
        if body.entry_mode == "formal" and cp_set["status"] != "locked":
            raise HTTPException(409, "正式检查要求要点表已人工锁定；不想锁定请选「先不锁定，直接检查」")
        if body.entry_mode == "skip_stage1" and cp_set["status"] == "locked":
            raise HTTPException(409, "要点表已经锁定，请用正式检查")

        if not conn.execute(
            "SELECT 1 FROM app.checkpoints WHERE tenant_id = %s AND checkpoint_set_id = %s "
            "AND status <> 'deprecated' LIMIT 1",
            (identity.tenant_id, body.checkpoint_set_id),
        ).fetchone():
            raise HTTPException(409, "要点表中没有可检查的要求，请先补全要点表")

        try:
            row = conn.execute(
                f"""
                INSERT INTO app.review_runs
                       (tenant_id, project_id, is_drill, checkpoint_set_id,
                        checkpoint_set_was_locked_at_submit, bid_batch_id, entry_mode)
                VALUES (%s, %s, %s, %s, false, %s, %s)
                RETURNING {RUN_COLUMNS}
                """,
                (
                    identity.tenant_id,
                    project_id,
                    project["is_drill"],
                    body.checkpoint_set_id,
                    body.bid_batch_id,
                    body.entry_mode,
                ),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "这份投标文件已有检查正在进行，请不要重复发起") from None

        conn.execute(
            "INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES (%s, %s, 'prepare_run', %s)",
            (identity.tenant_id, row["id"], row["id"]),
        )
        attach_execution_receipts(conn, identity.tenant_id, [row])
    return _run_payload(row)


@router.get("/projects/{project_id}/review-runs")
def list_review_runs(
    project_id: UUID,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> list[dict]:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        rows = conn.execute(
            f"""
            SELECT {RUN_COLUMNS}
              FROM app.review_runs
             WHERE tenant_id = %s AND project_id = %s
             ORDER BY submitted_at DESC, id DESC
            """,
            (identity.tenant_id, project_id),
        ).fetchall()
        attach_execution_receipts(conn, identity.tenant_id, rows)
    return [_run_payload(r) for r in rows]


@router.get("/review-runs/{run_id}")
def get_review_run(
    run_id: UUID,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict:
    """查单次检查的状态与实时进度（页面解析、要点核查、报价核查、问题汇总）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        run = load_review_run(conn, identity, run_id)

        total_pages = conn.execute(
            "SELECT COALESCE(SUM(page_count), 0) AS n FROM app.documents WHERE tenant_id = %s AND batch_id = %s",
            (identity.tenant_id, run["bid_batch_id"]),
        ).fetchone()["n"]

        page_counts = {"ok": 0, "fast_fail": 0}
        failed_pages = []
        unavailable = False
        # 同批文件共享逐页记录，排队期间取消也从未读过这些页。
        if run["status"] != "queued" and run["started_at"] is not None:
            for row in conn.execute(
                """
                SELECT dp.parse_status, COUNT(*) AS n
                  FROM app.document_pages dp
                  JOIN app.documents d ON d.tenant_id = dp.tenant_id AND d.id = dp.document_id
                 WHERE dp.tenant_id = %s AND d.batch_id = %s AND dp.parse_status IN ('ok', 'fast_fail')
                 GROUP BY dp.parse_status
                """,
                (identity.tenant_id, run["bid_batch_id"]),
            ).fetchall():
                page_counts[row["parse_status"]] = row["n"]

            failed_pages = conn.execute(
                """
                SELECT dp.document_id, d.file_name, dp.page_no, dp.error_message
                  FROM app.document_pages dp
                  JOIN app.documents d ON d.tenant_id = dp.tenant_id AND d.id = dp.document_id
                 WHERE dp.tenant_id = %s AND d.batch_id = %s AND dp.parse_status = 'fast_fail'
                 ORDER BY d.uploaded_at, d.id, dp.page_no
                """,
                (identity.tenant_id, run["bid_batch_id"]),
            ).fetchall()

            # 读取明细后再核对，覆盖查询过程中另一轮刚好重置页面的情况。
            unavailable = pages_reprocessed(conn, identity.tenant_id, run["bid_batch_id"], run_id)
        for page in failed_pages:
            page["error_message"] = public_page_error(page["error_message"])

        total_checkpoints = conn.execute(
            "SELECT COUNT(*) AS n FROM app.checkpoints "
            "WHERE tenant_id = %s AND checkpoint_set_id = %s AND status <> 'deprecated'",
            (identity.tenant_id, run["checkpoint_set_id"]),
        ).fetchone()["n"]

        cp_counts = {"succeeded": 0, "failed": 0, "cancelled": 0}
        jobs_summary = {"pending": 0, "leased": 0, "succeeded": 0, "failed": 0, "cancelled": 0}
        quotes_status = "not_queued"
        for row in conn.execute(
            "SELECT job_type, status, COUNT(*) AS n FROM app.review_jobs "
            "WHERE tenant_id = %s AND run_id = %s GROUP BY job_type, status",
            (identity.tenant_id, run_id),
        ).fetchall():
            jobs_summary[row["status"]] += row["n"]
            if row["job_type"] == "check_checkpoint" and row["status"] in cp_counts:
                cp_counts[row["status"]] = row["n"]
            elif row["job_type"] == "check_quotes":
                quotes_status = row["status"]

        findings_summary = {"red": 0, "yellow": 0, "need_human": 0, "check_failed": 0}
        for row in conn.execute(
            "SELECT level, finding_type, COUNT(*) AS n FROM app.review_findings "
            "WHERE tenant_id = %s AND run_id = %s GROUP BY level, finding_type",
            (identity.tenant_id, run_id),
        ).fetchall():
            if row["finding_type"] == "check_failed":
                findings_summary["check_failed"] += row["n"]
            elif row["level"] in findings_summary:
                findings_summary[row["level"]] += row["n"]

        attach_execution_receipts(conn, identity.tenant_id, [run])
    payload = _run_payload(run)
    payload["pages"] = {
        "total": total_pages,
        "done": page_counts["ok"] + page_counts["fast_fail"],
        "ok": page_counts["ok"],
        "fast_fail": page_counts["fast_fail"],
        "failed_pages": failed_pages,
    }
    if unavailable:
        payload["page_history_unavailable"] = True
        payload["pages"].update(done=None, ok=None, fast_fail=None, failed_pages=[])
    payload["checkpoints"] = {
        "total": total_checkpoints,
        "done": cp_counts["succeeded"] + cp_counts["failed"],
        "succeeded": cp_counts["succeeded"],
        "failed": cp_counts["failed"],
        "cancelled": cp_counts["cancelled"],
    }
    payload["quotes"] = {"status": quotes_status}
    payload["jobs_summary"] = jobs_summary
    payload["findings_summary"] = findings_summary
    return payload


@router.post("/review-runs/{run_id}/cancel")
def cancel_review_run(
    run_id: UUID,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict:
    """协作取消检查：只写 cancel_requested_at，由后台 Worker 停下手里的活并收尾。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        run = load_review_run(conn, identity, run_id, lock=True)
        if run["status"] in ("completed", "failed"):
            raise HTTPException(409, "检查已经结束，无法取消")
        if run["status"] == "cancelled" or run["cancel_requested_at"] is not None:
            attach_execution_receipts(conn, identity.tenant_id, [run])
            return _run_payload(run)

        row = conn.execute(
            f"""
            UPDATE app.review_runs
               SET cancel_requested_at = now()
             WHERE tenant_id = %s AND id = %s
            RETURNING {RUN_COLUMNS}
            """,
            (identity.tenant_id, run_id),
        ).fetchone()
        if not run["is_drill"]:
            audit.write(conn, identity, run["project_id"], "review_run", run_id, "cancel")
        attach_execution_receipts(conn, identity.tenant_id, [row])
    return _run_payload(row)
