"""解析服务端会话，在租户事务内核验企业与账号状态。"""

from contextlib import nullcontext
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from psycopg import Connection

from .auth_crypto import hash_session_token
from .db import Database
from .tracing import current_span

DEV_IDENTITY_COOKIE = "dev_identity"
SESSION_COOKIE = "bid_session"


@dataclass(frozen=True)
class Identity:
    tenant_id: UUID
    user_id: UUID
    display_name: str
    tenant_name: str
    email: str | None = None
    is_tenant_admin: bool = False
    session_id: UUID | None = None

    def public_info(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "tenant_name": self.tenant_name,
            "user_id": self.user_id,
            "display_name": self.display_name,
            "email": self.email,
            "is_tenant_admin": self.is_tenant_admin,
        }


def _parse_dev_cookie(value: str) -> tuple[UUID, UUID] | None:
    try:
        tenant, user = value.split(":", 1)
        return UUID(tenant), UUID(user)
    except ValueError:
        return None


def load_identity(
    db: Database, tenant_id: UUID, user_id: UUID, session_id: UUID | None = None,
    *, locked_tx: Connection | None = None,
) -> Identity | None:
    """签发会话时复用调用方的租户事务并锁定账号，串行处理停用、重置与登录。"""
    with (nullcontext(locked_tx) if locked_tx is not None else db.tenant_tx(tenant_id)) as conn:
        row = conn.execute(
            """
            SELECT u.display_name, u.email, u.is_tenant_admin, t.name AS tenant_name
              FROM app.users u JOIN app.tenants t ON t.id = u.tenant_id
             WHERE u.tenant_id = %s AND u.id = %s AND u.status = 'active' AND t.status = 'active'
            """ + (" FOR UPDATE OF u" if locked_tx is not None else ""),
            (tenant_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return Identity(tenant_id, user_id, session_id=session_id, **row)


def lookup_session(db: Database, token_hash: str) -> dict | None:
    with db.auth_tx() as conn:
        return conn.execute("SELECT * FROM app.auth_lookup_session(%s)", (token_hash,)).fetchone()


def current_identity(request: Request) -> Identity:
    db = request.app.state.db
    identity = None
    token = request.cookies.get(SESSION_COOKIE)
    if token and (session := lookup_session(db, hash_session_token(token))):
        identity = load_identity(db, session["tenant_id"], session["user_id"], session["session_id"])

    if identity is None and request.app.state.settings.dev_identity_switch:
        parsed = _parse_dev_cookie(request.cookies.get(DEV_IDENTITY_COOKIE, ""))
        if parsed is None:
            raise HTTPException(401, "请先在页面右上角选择一个测试身份")
        identity = load_identity(db, *parsed)
    if identity is None:
        raise HTTPException(401, "请先登录")

    s = current_span()
    if s is not None:
        s.set(tenant_id=identity.tenant_id, user_id=identity.user_id)
    return identity


def require_tenant_admin(identity: Identity = Depends(current_identity)) -> Identity:
    if not identity.is_tenant_admin:
        raise HTTPException(403, "仅企业管理员可执行此操作")
    return identity
