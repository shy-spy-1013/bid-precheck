"""项目：我的项目列表、单个项目（F1），新建项目（F2）。"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, Field

from ..authz import require_project_role
from ..identity import Identity, current_identity
from .review_runs import attach_execution_receipts

router = APIRouter(prefix="/api")

PURGE_COLUMNS = """COALESCE(pj.status, CASE WHEN p.purged_at IS NULL THEN 'none' ELSE 'pending' END) AS purge_status,
                   COALESCE(pj.receipt_json,'{}'::jsonb) AS purge_receipt"""
PURGE_JOIN = """LEFT JOIN LATERAL (
    SELECT status,receipt_json FROM app.purge_jobs
     WHERE tenant_id=p.tenant_id AND project_id=p.id ORDER BY created_at DESC,id DESC LIMIT 1
) pj ON true"""
PROJECT_COLUMNS = "p.id, p.name, p.is_drill, p.bid_deadline, p.purged_at, p.created_at"


@router.get("/me")
def me(identity: Identity = Depends(current_identity)) -> dict:
    return identity.public_info()


@router.get("/projects")
def list_projects(request: Request, identity: Identity = Depends(current_identity)) -> list[dict]:
    """只列我是成员的项目；按截标时间排，没填截标时间的排最后（Schema B.1），并推导展示进度。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        rows = conn.execute(
            f"""
            SELECT {PROJECT_COLUMNS}, {PURGE_COLUMNS}, pm.role AS my_role,
                   tb.id AS tb_id, tb.status AS tb_status, tb.doc_count AS tb_doc_count, tb.total_pages AS tb_total_pages,
                   cs_lat.id AS cs_id, cs_lat.version_no AS cs_version_no, cs_lat.status AS cs_status,
                   cs_lat.checkpoint_count AS cs_checkpoint_count,
                   rr_lat.id AS rr_id, rr_lat.status AS rr_status, rr_lat.entry_mode AS rr_entry_mode,
                   rr_lat.checkpoint_set_was_locked_at_submit AS rr_locked_at_submit,
                   rr_lat.submitted_at AS rr_submitted_at, rr_lat.finished_at AS rr_finished_at,
                   rr_lat.cancel_requested_at AS rr_cancel_requested_at,
                   rr_lat.f_red, rr_lat.f_yellow, rr_lat.f_need_human, rr_lat.f_check_failed
              FROM app.projects p {PURGE_JOIN}
              JOIN app.project_members pm ON pm.tenant_id = p.tenant_id AND pm.project_id = p.id
              LEFT JOIN LATERAL (
                SELECT b.id, b.status,
                       COUNT(d.id) AS doc_count,
                       COALESCE(SUM(d.page_count), 0) AS total_pages
                  FROM app.document_batches b
                  LEFT JOIN app.documents d ON d.tenant_id = b.tenant_id AND d.batch_id = b.id
                 WHERE b.tenant_id = p.tenant_id AND b.project_id = p.id
                   AND b.batch_type = 'tender_init' AND b.status <> 'aborted'
                 GROUP BY b.id, b.status, b.batch_no, b.created_at
                 ORDER BY b.batch_no DESC, b.created_at DESC
                 LIMIT 1
              ) tb ON true
              LEFT JOIN LATERAL (
                SELECT cs.id, cs.version_no, cs.status,
                       COUNT(cp.id) FILTER (WHERE cp.status <> 'deprecated') AS checkpoint_count
                  FROM app.checkpoint_sets cs
                  LEFT JOIN app.checkpoints cp ON cp.tenant_id = cs.tenant_id AND cp.checkpoint_set_id = cs.id
                 WHERE cs.tenant_id = p.tenant_id AND cs.project_id = p.id
                 GROUP BY cs.id, cs.version_no, cs.status
                 ORDER BY cs.version_no DESC
                 LIMIT 1
              ) cs_lat ON true
              LEFT JOIN LATERAL (
                SELECT rr.id, rr.status, rr.entry_mode, rr.checkpoint_set_was_locked_at_submit,
                       rr.submitted_at, rr.finished_at, rr.cancel_requested_at,
                       COUNT(rf.id) FILTER (WHERE rf.finding_type <> 'check_failed' AND rf.level = 'red') AS f_red,
                       COUNT(rf.id) FILTER (WHERE rf.finding_type <> 'check_failed' AND rf.level = 'yellow') AS f_yellow,
                       COUNT(rf.id) FILTER (WHERE rf.finding_type <> 'check_failed' AND rf.level = 'need_human') AS f_need_human,
                       COUNT(rf.id) FILTER (WHERE rf.finding_type = 'check_failed') AS f_check_failed
                  FROM app.review_runs rr
                  LEFT JOIN app.review_findings rf ON rf.tenant_id = rr.tenant_id AND rf.run_id = rr.id
                 WHERE rr.tenant_id = p.tenant_id AND rr.project_id = p.id
                 GROUP BY rr.id, rr.status, rr.entry_mode, rr.checkpoint_set_was_locked_at_submit,
                          rr.submitted_at, rr.finished_at, rr.cancel_requested_at
                 ORDER BY rr.submitted_at DESC, rr.id DESC
                 LIMIT 1
              ) rr_lat ON true
             WHERE p.tenant_id = %s AND pm.user_id = %s
             ORDER BY p.bid_deadline ASC NULLS LAST, p.created_at DESC
            """,
            (identity.tenant_id, identity.user_id),
        ).fetchall()
        latest = {r["rr_id"]: {"id": r["rr_id"]} for r in rows if r["rr_id"]}
        attach_execution_receipts(conn, identity.tenant_id, list(latest.values()))
    result = []
    for r in rows:
        result.append({
            "id": r["id"],
            "name": r["name"],
            "is_drill": r["is_drill"],
            "bid_deadline": r["bid_deadline"],
            "purged_at": r["purged_at"],
            "purge_status": r["purge_status"], "purge_receipt": r["purge_receipt"],
            "created_at": r["created_at"],
            "my_role": r["my_role"],
            "tender_batch": (
                {
                    "id": r["tb_id"],
                    "status": r["tb_status"],
                    "doc_count": r["tb_doc_count"],
                    "total_pages": r["tb_total_pages"],
                }
                if r["tb_id"] is not None
                else None
            ),
            "latest_checkpoint_set": (
                {
                    "id": r["cs_id"],
                    "version_no": r["cs_version_no"],
                    "status": r["cs_status"],
                    "checkpoint_count": r["cs_checkpoint_count"],
                }
                if r["cs_id"] is not None
                else None
            ),
            "latest_review_run": (
                {
                    **latest[r["rr_id"]],
                    "status": r["rr_status"],
                    "entry_mode": r["rr_entry_mode"],
                    "checkpoint_set_was_locked_at_submit": r["rr_locked_at_submit"],
                    "submitted_at": r["rr_submitted_at"],
                    "finished_at": r["rr_finished_at"],
                    "cancel_requested_at": r["rr_cancel_requested_at"],
                    "findings_summary": {
                        "red": r["f_red"] or 0,
                        "yellow": r["f_yellow"] or 0,
                        "need_human": r["f_need_human"] or 0,
                        "check_failed": r["f_check_failed"] or 0,
                    },
                }
                if r["rr_id"] is not None
                else None
            ),
        })
    return result


@router.get("/projects/{project_id}")
def get_project(project_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        role = require_project_role(conn, identity, project_id)
        row = conn.execute(
            f"SELECT {PROJECT_COLUMNS}, {PURGE_COLUMNS} FROM app.projects p {PURGE_JOIN} WHERE p.tenant_id = %s AND p.id = %s",
            (identity.tenant_id, project_id),
        ).fetchone()
    return {**row, "my_role": role}


class NewProject(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    is_drill: bool = False
    bid_deadline: AwareDatetime | None = None


@router.post("/projects", status_code=201)
def create_project(body: NewProject, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    """企业里任何在职用户都能建项目，建的人自动成为项目负责人（admin）。

    演练项目建好后不能转正式（数据库触发器保证）。
    操作记录的动作清单里没有「新建」，所以建项目本身不写操作记录（项目表自带创建人、创建时间）。
    """
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "项目名不能为空")
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        row = conn.execute(
            f"""
            INSERT INTO app.projects AS p (tenant_id, name, created_by, is_drill, bid_deadline)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING {PROJECT_COLUMNS}
            """,
            (identity.tenant_id, name, identity.user_id, body.is_drill, body.bid_deadline),
        ).fetchone()
        conn.execute(
            "INSERT INTO app.project_members (tenant_id, project_id, user_id, role) VALUES (%s, %s, %s, 'admin')",
            (identity.tenant_id, row["id"], identity.user_id),
        )
    return {**row, "my_role": "admin"}


@router.get("/projects/{project_id}/audit-logs")
def list_project_audit_logs(
    project_id: UUID,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    identity: Identity = Depends(current_identity),
) -> list[dict]:
    """查看项目操作记录（成员可读；项目标记结标清理后立即遮蔽副表内容，主记录与指纹永久保留）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        return conn.execute(
            """
            SELECT a.id, a.project_id, a.target_type, a.target_id, a.action,
                   a.operator_id, u.display_name AS operator_name,
                   a.reason, a.payload_sha256,
                   CASE WHEN p.purged_at IS NULL THEN ap.before_after_json ELSE NULL END AS payload,
                   a.created_at
              FROM app.audit_logs a
              JOIN app.projects p
                ON p.tenant_id = a.tenant_id AND p.id = a.project_id
              LEFT JOIN app.audit_log_payloads ap
                ON ap.tenant_id = a.tenant_id AND ap.audit_log_id = a.id
              LEFT JOIN app.users u
                ON u.tenant_id = a.tenant_id AND u.id = a.operator_id
             WHERE a.tenant_id = %s AND a.project_id = %s
             ORDER BY a.created_at DESC, a.id DESC
             LIMIT %s OFFSET %s
            """,
            (identity.tenant_id, project_id, limit, offset),
        ).fetchall()


@router.get("/projects/{project_id}/checkpoint-sets")
def list_checkpoint_sets(project_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> list[dict]:
    """列出项目的要点表版本与有效要点数（成员可读，非成员 404）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        return conn.execute(
            """
            SELECT cs.id, cs.project_id, cs.version_no, cs.source_batch_id,
                   cs.status, cs.locked_at, cs.created_at,
                   COUNT(cp.id) FILTER (WHERE cp.status <> 'deprecated') AS checkpoint_count
              FROM app.checkpoint_sets cs
              LEFT JOIN app.checkpoints cp
                ON cp.tenant_id = cs.tenant_id AND cp.checkpoint_set_id = cs.id
             WHERE cs.tenant_id = %s AND cs.project_id = %s
             GROUP BY cs.id, cs.project_id, cs.version_no, cs.source_batch_id,
                      cs.status, cs.locked_at, cs.created_at
             ORDER BY cs.version_no DESC
            """,
            (identity.tenant_id, project_id),
        ).fetchall()
