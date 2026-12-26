"""当前是谁：每个请求先确定身份，再决定能看什么。

正式登录还没设计，所以现在只有一种来源：
开发期切换身份（cookie dev_identity，值为「租户编号:用户编号」）。这个 cookie 只是「我想以谁的身份操作」的声明，
每个请求都在该租户的事务里回库核对：用户要真实存在、属于这个租户、状态正常，租户也没被停用。

开发期切换身份关闭时（正式配置），所有业务接口一律 401：宁可用不了，也不放无身份的请求进来。
"""

from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, Request

from .db import Database
from .tracing import current_span

DEV_IDENTITY_COOKIE = "dev_identity"


@dataclass(frozen=True)
class Identity:
    tenant_id: UUID
    user_id: UUID
    display_name: str
    tenant_name: str


def _parse_dev_cookie(value: str) -> tuple[UUID, UUID] | None:
    try:
        tenant, user = value.split(":", 1)
        return UUID(tenant), UUID(user)
    except ValueError:
        return None


def load_identity(db: Database, tenant_id: UUID, user_id: UUID) -> Identity | None:
    """在该租户的事务里核对用户；对不上（不存在、不属于该租户、已停用）都返回 None。"""
    with db.tenant_tx(tenant_id) as conn:
        row = conn.execute(
            """
            SELECT u.display_name, u.status AS user_status, t.name AS tenant_name, t.status AS tenant_status
              FROM app.users u
              JOIN app.tenants t ON t.id = u.tenant_id
             WHERE u.tenant_id = %s AND u.id = %s
            """,
            (tenant_id, user_id),
        ).fetchone()
    if row is None or row["user_status"] != "active" or row["tenant_status"] != "active":
        return None
    return Identity(tenant_id, user_id, row["display_name"], row["tenant_name"])


def current_identity(request: Request) -> Identity:
    """FastAPI 依赖：所有业务接口都要先过这一步。"""
    settings = request.app.state.settings
    if not settings.dev_identity_switch:
        raise HTTPException(401, "正式登录尚未实现")

    raw = request.cookies.get(DEV_IDENTITY_COOKIE)
    parsed = _parse_dev_cookie(raw) if raw else None
    if parsed is None:
        raise HTTPException(401, "请先在页面右上角选择一个测试身份")

    identity = load_identity(request.app.state.db, *parsed)
    if identity is None:
        raise HTTPException(401, "身份无效：用户不存在、不属于该企业或已停用")

    s = current_span()
    if s is not None:
        s.set(tenant_id=identity.tenant_id, user_id=identity.user_id)
    return identity
