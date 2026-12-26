"""项目成员管理与负责人确认结标清理。"""

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import Connection
from pydantic import BaseModel

from .. import audit
from ..authz import NOT_FOUND, require_project_role
from ..identity import Identity, current_identity
from ..purge import StorageCleanupError, purge_project_physical
from ..tracing import current_span, log_sanitized_error

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")
Member = Annotated[Identity, Depends(current_identity)]
ADMIN = frozenset({"admin"})


class Role(BaseModel):
    role: Literal["tech", "commercial", "admin"]


class NewMember(Role):
    user_id: UUID


class Purge(BaseModel):
    confirm_project_name: str


def _lock_project(conn: Connection, user: Identity, pid: UUID) -> dict:
    project = conn.execute(
        """SELECT p.id,p.name,p.is_drill,p.purged_at FROM app.projects p
             JOIN app.project_members m ON m.tenant_id=p.tenant_id AND m.project_id=p.id
            WHERE p.tenant_id=%s AND p.id=%s AND m.user_id=%s FOR UPDATE OF p""",
        (user.tenant_id, pid, user.user_id),
    ).fetchone()
    if not project:
        raise HTTPException(404, NOT_FOUND)
    # 必须在拿到锁之后查权限，防止等待期间已被移出或降级。
    require_project_role(conn, user, pid, ADMIN)
    if project["purged_at"] is not None:
        raise HTTPException(409, "项目已完成结标清理")
    return project


@router.get("/projects/{project_id}/members")
def members(project_id: UUID, request: Request, user: Member) -> list[dict]:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        require_project_role(conn, user, project_id)
        return conn.execute(
            """SELECT m.user_id,u.display_name,u.email,u.department,m.role,m.created_at
                 FROM app.project_members m JOIN app.users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
                WHERE m.tenant_id=%s AND m.project_id=%s
                ORDER BY CASE m.role WHEN 'admin' THEN 1 WHEN 'tech' THEN 2 ELSE 3 END,m.created_at,m.user_id""",
            (user.tenant_id, project_id),
        ).fetchall()


@router.get("/tenant/users")
def tenant_users(request: Request, user: Member) -> list[dict]:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return conn.execute(
            """SELECT id,display_name,email,department FROM app.users
                WHERE tenant_id=%s AND status='active' ORDER BY display_name,id""", (user.tenant_id,),
        ).fetchall()


def _record(conn: Connection, user: Identity, project: dict, uid: UUID, before: str | None, after: str | None):
    if not project["is_drill"]:
        audit.write(conn, user, project["id"], "project_member", uid, "role_change",
                    payload={"before": before, "after": after})


@router.post("/projects/{project_id}/members", status_code=201)
def add_member(project_id: UUID, body: NewMember, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        project = _lock_project(conn, user, project_id)
        if not conn.execute(
            "SELECT 1 FROM app.users WHERE tenant_id=%s AND id=%s AND status='active' FOR SHARE",
            (user.tenant_id, body.user_id),
        ).fetchone():
            raise HTTPException(404, "找不到该企业的在职用户")
        row = conn.execute(
            """INSERT INTO app.project_members (tenant_id,project_id,user_id,role) VALUES (%s,%s,%s,%s)
               ON CONFLICT DO NOTHING RETURNING user_id,role,created_at""",
            (user.tenant_id, project_id, body.user_id, body.role),
        ).fetchone()
        if not row:
            raise HTTPException(409, "该用户已是项目成员")
        _record(conn, user, project, body.user_id, None, body.role)
        return row


def _change(conn: Connection, user: Identity, pid: UUID, uid: UUID, role: str | None) -> dict:
    project = _lock_project(conn, user, pid)
    key = (user.tenant_id, pid, uid)
    where = "WHERE tenant_id=%s AND project_id=%s AND user_id=%s"
    old = conn.execute(f"SELECT role FROM app.project_members {where}", key).fetchone()
    if not old:
        raise HTTPException(404, "找不到该项目成员")
    if old["role"] == "admin" and role != "admin" and not conn.execute(
        """SELECT 1 FROM app.project_members WHERE tenant_id=%s AND project_id=%s
              AND user_id<>%s AND role='admin' LIMIT 1""", key,
    ).fetchone():
        raise HTTPException(409, "项目至少要保留一位负责人")
    if role is None:
        conn.execute(f"DELETE FROM app.project_members {where}", key)
    else:
        conn.execute(f"UPDATE app.project_members SET role=%s {where}", (role, *key))
    _record(conn, user, project, uid, old["role"], role)
    return {"user_id": uid, "role": role}


@router.patch("/projects/{project_id}/members/{user_id}")
def change_role(project_id: UUID, user_id: UUID, body: Role, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _change(conn, user, project_id, user_id, body.role)


@router.delete("/projects/{project_id}/members/{user_id}")
def remove_member(project_id: UUID, user_id: UUID, request: Request, user: Member) -> dict:
    with request.app.state.db.tenant_tx(user.tenant_id) as conn:
        return _change(conn, user, project_id, user_id, None)


@router.post("/projects/{project_id}/purge")
def purge(project_id: UUID, body: Purge, request: Request, user: Member) -> dict:
    state = request.app.state
    key = (user.tenant_id, project_id)
    with state.db.tenant_tx(user.tenant_id) as conn:
        project = _lock_project(conn, user, project_id)
        if body.confirm_project_name.strip() != project["name"]:
            raise HTTPException(422, "输入的项目名称与当前项目不一致")
        for table in ("review_runs", "tender_jobs"):
            if conn.execute(
                f"SELECT 1 FROM app.{table} WHERE tenant_id=%s AND project_id=%s AND status IN ('queued','running') LIMIT 1",
                key,
            ).fetchone():
                raise HTTPException(409, "项目还有进行中的任务，请等待结束或取消后再清理")
        mark = conn.execute(
            """UPDATE app.projects SET purged_at=now(),outline_json=NULL
                WHERE tenant_id=%s AND id=%s RETURNING purged_at""", key,
        ).fetchone()
        conn.execute(
            """UPDATE app.addendum_proposals
                  SET status='rejected',confirmed_by=%s,confirmed_at=now(),diff_items_json=NULL
                WHERE tenant_id=%s AND project_id=%s AND status IN ('parsing','pending_confirm')""",
            (user.user_id, *key),
        )
        conn.execute(
            """UPDATE app.addendum_proposals SET diff_items_json=NULL
                WHERE tenant_id=%s AND project_id=%s AND status IN ('applied','rejected')
                  AND diff_items_json IS NOT NULL""", key,
        )
        if not project["is_drill"]:
            audit.write(conn, user, project_id, "project", project_id, "data_purge", reason="结标清理原文件与敏感内容")

    # 先提交只读标记，任何后续失败都不能让项目恢复可写。
    try:
        stats = purge_project_physical(state.settings, state.storage, *key)
    except Exception as exc:
        trace = current_span()
        log_sanitized_error(logger, "结标物理清理未完成", trace.trace_id if trace else "-", exc)
        stats = exc.stats if isinstance(exc, StorageCleanupError) else dict(
            storage_deleted_count=0, db_cleanup=None, legacy_quote_rows=None, physical_cleanup_pending=True,
        )
    return {"project_id": project_id, **mark, **stats}
