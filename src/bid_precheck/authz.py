"""项目级权限。

分两层：
- 租户边界由数据库行级安全守，应用层查询也同时写死 tenant_id = 当前租户（双保险）。
- 项目边界（谁是这个项目的成员、什么角色）只在这里查，不写进行级安全。

不是成员一律回 404「项目不存在或你不是该项目成员」，不回 403，免得让人借此试出别的项目是否存在。
是成员但角色不够才回 403。
技术、商务、负责人都能操作上传批次，管理成员、改角色和结标清理仅限负责人。
"""

from uuid import UUID

from fastapi import HTTPException
from psycopg import Connection

from .identity import Identity

ALL_ROLES = frozenset({"tech", "commercial", "admin"})

NOT_FOUND = "项目不存在或你不是该项目成员"


def require_project_role(
    conn: Connection, identity: Identity, project_id: UUID, allowed: frozenset[str] = ALL_ROLES
) -> str:
    row = conn.execute(
        "SELECT role FROM app.project_members WHERE tenant_id = %s AND project_id = %s AND user_id = %s",
        (identity.tenant_id, project_id, identity.user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, NOT_FOUND)
    if row["role"] not in allowed:
        raise HTTPException(403, "你在这个项目里的角色不能做这个操作")
    return row["role"]


def load_batch(conn: Connection, identity: Identity, batch_id: UUID, *, lock: bool = False) -> dict:
    """取批次和它所属项目的状态，并校验当前用户是该项目成员（不是成员同样回 404）。

    联接成员表，非成员匹配不到行，不会等批次锁。lock=True 时共享锁保护项目清理状态，
    批次行用 FOR UPDATE 让同一批次的上传、删除、封存排队。
    """
    row = conn.execute(
        f"""
        SELECT b.id, b.project_id, b.batch_type, b.batch_no, b.status, b.addendum_seq, b.official_issued_date,
               b.created_at, p.is_drill, p.purged_at
          FROM app.document_batches b
          JOIN app.projects p ON p.tenant_id = b.tenant_id AND p.id = b.project_id
          JOIN app.project_members pm ON pm.tenant_id = b.tenant_id AND pm.project_id = b.project_id
         WHERE b.tenant_id = %s AND b.id = %s AND pm.user_id = %s
         {"FOR SHARE OF p FOR UPDATE OF b" if lock else ""}
        """,
        (identity.tenant_id, batch_id, identity.user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "找不到这批文件或你不是该项目成员")
    return row


def load_review_run(conn: Connection, identity: Identity, run_id: UUID, *, lock: bool = False) -> dict:
    """取检查记录和所属项目状态，并校验当前用户是该项目成员（不是成员回 404）。

    联接成员表，非成员匹配不到行，不会等检查锁。lock=True 时共享锁保护项目清理状态，
    检查行用 FOR UPDATE 让同时申请取消 / 推进状态排队。
    """
    row = conn.execute(
        f"""
        SELECT r.id, r.project_id, r.is_drill, r.checkpoint_set_id, r.checkpoint_set_was_locked_at_submit,
               r.bid_batch_id, r.entry_mode, r.status, r.submitted_at, r.started_at, r.finished_at,
               r.cancel_requested_at, r.cost_cny, p.purged_at
          FROM app.review_runs r
          JOIN app.projects p ON p.tenant_id = r.tenant_id AND p.id = r.project_id
          JOIN app.project_members pm ON pm.tenant_id = r.tenant_id AND pm.project_id = r.project_id
         WHERE r.tenant_id = %s AND r.id = %s AND pm.user_id = %s
         {"FOR SHARE OF p FOR UPDATE OF r" if lock else ""}
        """,
        (identity.tenant_id, run_id, identity.user_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "检查记录不存在或你不是该项目成员")
    return row


def pages_reprocessed(conn: Connection, tenant_id: UUID, batch_id: UUID, run_id: UUID) -> bool:
    """已验证项目成员后调用。共享页面被后续轮次重读时，不能冒充本轮原始记录。"""
    row = conn.execute(
        """
        SELECT r.started_at, EXISTS (
            SELECT 1 FROM app.review_runs newer
             WHERE newer.tenant_id = r.tenant_id AND newer.bid_batch_id = r.bid_batch_id
               AND newer.id <> r.id AND newer.started_at >= r.finished_at
               AND EXISTS (SELECT 1 FROM app.review_jobs j
                            WHERE j.tenant_id = newer.tenant_id AND j.run_id = newer.id
                              AND j.job_type = 'parse_page')
        ) AS reprocessed
          FROM app.review_runs r
         WHERE r.tenant_id = %s AND r.bid_batch_id = %s AND r.id = %s
        """,
        (tenant_id, batch_id, run_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "找不到这批文件对应的检查记录")
    if row["started_at"] is None:
        raise HTTPException(409, "这轮检查尚未开始读取文件，暂无逐页记录")
    return row["reprocessed"]
