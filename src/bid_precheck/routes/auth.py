"""邮箱登录、会话生命周期与企业账号维护。"""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import Connection
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .. import audit, auth_crypto
from ..config import Settings
from ..identity import (
    DEV_IDENTITY_COOKIE, SESSION_COOKIE, Identity, current_identity, load_identity,
    lookup_session, require_tenant_admin,
)

router = APIRouter(prefix="/api")
INVALID_LOGIN = "邮箱或密码错误"
LAST_ADMIN = "企业至少要保留一位在职管理员"
USER_COLUMNS = "id, display_name, email, department, status, is_tenant_admin, created_at"
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]+$")]


class AuthBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Login(AuthBody):
    email: str
    password: str = Field(repr=False)


class ResetPassword(AuthBody):
    new_password: str = Field(repr=False)


class ChangePassword(ResetPassword):
    old_password: str = Field(repr=False)


class CreateUser(Login):
    display_name: Name
    department: Name | None = None
    is_tenant_admin: bool = Field(default=False, strict=True)


class UpdateUser(AuthBody):
    display_name: Name | None = None
    department: Name | None = None
    status: Literal["active", "disabled"] | None = None
    is_tenant_admin: bool | None = Field(default=None, strict=True)


def _email(value: str) -> str:
    try:
        return auth_crypto.normalize_email(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def _new_hash(password: str) -> str:
    try:
        auth_crypto.validate_password_policy(password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return auth_crypto.hash_password(password)


def _credential(conn: Connection, email: str) -> dict | None:
    return conn.execute("SELECT * FROM app.auth_lookup_credential(%s)", (email,)).fetchone()


def _check_lock(credential: dict) -> None:
    if credential["locked_until"] and credential["locked_until"] > datetime.now(timezone.utc):
        raise HTTPException(429, "尝试次数过多，请稍后再试")


def _save_password(conn: Connection, tenant_id: UUID, user_id: UUID, email: str, digest: str) -> None:
    try:
        conn.execute("SELECT app.auth_upsert_credential(%s, %s, %s, %s)", (tenant_id, user_id, email, digest))
    except UniqueViolation:
        raise HTTPException(409, "该邮箱已被注册") from None


def _create_session(conn: Connection, identity: Identity, settings: Settings) -> tuple[str, UUID]:
    token = auth_crypto.generate_session_token()
    row = conn.execute(
        "SELECT id FROM app.auth_create_session(%s, %s, %s, %s)",
        (identity.tenant_id, identity.user_id, auth_crypto.hash_session_token(token), settings.session_ttl_seconds),
    ).fetchone()
    return token, row["id"]


def _set_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax", secure=settings.session_cookie_secure,
        max_age=settings.session_ttl_seconds, path="/",
    )


@router.post("/auth/login")
def login(body: Login, request: Request, response: Response) -> dict:
    db, settings = request.app.state.db, request.app.state.settings
    email = _email(body.email)
    with db.auth_tx() as conn:
        credential = _credential(conn, email)
    if credential is None:
        auth_crypto.verify_dummy_password(body.password)
        raise HTTPException(401, INVALID_LOGIN)
    _check_lock(credential)
    digest = credential["password_hash"]
    valid = auth_crypto.verify_password(digest, body.password)
    tenant_id, user_id = credential["tenant_id"], credential["user_id"]
    with db.tenant_tx(tenant_id) as conn:
        identity = load_identity(db, tenant_id, user_id, locked_tx=conn)
        # 验密期间可能发生重置、停用或锁定，取得行锁后重新核对。
        latest = _credential(conn, email)
        if not latest or latest["user_id"] != user_id or latest["password_hash"] != digest:
            raise HTTPException(401, INVALID_LOGIN)
        _check_lock(latest)
        conn.execute(
            "SELECT app.auth_record_login_result(%s, %s, %s, %s, %s)",
            (tenant_id, user_id, valid, settings.auth_max_failed_attempts, settings.auth_lockout_minutes),
        )
        if valid and identity:
            if auth_crypto.needs_rehash(digest):
                _save_password(conn, tenant_id, user_id, email, auth_crypto.hash_password(body.password))
            token, _ = _create_session(conn, identity, settings)
    # 失败计数也需要提交。
    if not valid or identity is None:
        raise HTTPException(401, INVALID_LOGIN)
    _set_cookie(response, token, settings)
    return identity.public_info()


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    db, settings = request.app.state.db, request.app.state.settings
    if token := request.cookies.get(SESSION_COOKIE):
        digest = auth_crypto.hash_session_token(token)
        if session := lookup_session(db, digest):
            with db.tenant_tx(session["tenant_id"]) as conn:
                conn.execute("SELECT app.auth_revoke_session(%s)", (digest,))
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=settings.session_cookie_secure)
    if settings.dev_identity_switch:
        response.delete_cookie(DEV_IDENTITY_COOKIE, path="/")
    return {"ok": True}


@router.post("/auth/change-password")
def change_password(
    body: ChangePassword, request: Request, response: Response, identity: Identity = Depends(current_identity),
) -> dict:
    db, settings = request.app.state.db, request.app.state.settings
    tenant_id, user_id = identity.tenant_id, identity.user_id
    with db.tenant_tx(tenant_id) as conn:
        active = load_identity(db, tenant_id, user_id, locked_tx=conn)
        if not active:
            raise HTTPException(401, "请先登录")
        credential = _credential(conn, active.email) if active.email else None
        if not credential or credential["user_id"] != user_id:
            raise HTTPException(400, "当前账号未设置密码，请联系管理员重置")
        if not auth_crypto.verify_password(credential["password_hash"], body.old_password):
            raise HTTPException(400, "原密码错误")
        if body.new_password == body.old_password:
            raise HTTPException(422, "新密码不能与原密码相同")
        _save_password(conn, tenant_id, user_id, _email(active.email), _new_hash(body.new_password))
        token, session_id = _create_session(conn, active, settings)
        conn.execute("SELECT app.auth_revoke_user_sessions(%s, %s, %s)", (tenant_id, user_id, session_id))
        audit.write(conn, identity, None, "user", user_id, "edit", reason="用户修改密码")
    _set_cookie(response, token, settings)
    return {"ok": True}


@router.get("/admin/users")
def list_users(request: Request, identity: Identity = Depends(require_tenant_admin)) -> list[dict]:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        return conn.execute(
            f"SELECT {USER_COLUMNS} FROM app.users WHERE tenant_id = %s ORDER BY created_at, id",
            (identity.tenant_id,),
        ).fetchall()


def _lock_admins(conn: Connection, identity: Identity) -> set[UUID]:
    """按固定顺序加锁，在同一事务内复核操作者仍有管理权限。"""
    admins = conn.execute(
        """SELECT id FROM app.users WHERE tenant_id = %s AND is_tenant_admin AND status = 'active'
           ORDER BY id FOR UPDATE""",
        (identity.tenant_id,),
    ).fetchall()
    admin_ids = {row["id"] for row in admins}
    if identity.user_id not in admin_ids:
        raise HTTPException(403, "仅企业管理员可执行此操作")
    return admin_ids


@router.post("/admin/users", status_code=201)
def create_user(body: CreateUser, request: Request, identity: Identity = Depends(require_tenant_admin)) -> dict:
    email, digest = _email(body.email), _new_hash(body.password)
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        _lock_admins(conn, identity)
        try:
            user = conn.execute(
                f"""INSERT INTO app.users (tenant_id, email, display_name, department, is_tenant_admin)
                    VALUES (%s, %s, %s, %s, %s) RETURNING {USER_COLUMNS}""",
                (identity.tenant_id, email, body.display_name, body.department, body.is_tenant_admin),
            ).fetchone()
        except UniqueViolation:
            raise HTTPException(409, "该邮箱已被注册") from None
        _save_password(conn, identity.tenant_id, user["id"], email, digest)
        audit.write(
            conn, identity, None, "user", user["id"], "edit", reason="管理员新增账号",
            payload={key: user[key] for key in ("email", "display_name", "department", "is_tenant_admin")},
        )
    return user


def _target(conn: Connection, tenant_id: UUID, user_id: UUID) -> dict:
    user = conn.execute(
        f"SELECT {USER_COLUMNS} FROM app.users WHERE tenant_id = %s AND id = %s FOR UPDATE",
        (tenant_id, user_id),
    ).fetchone()
    if not user:
        raise HTTPException(404, "账号不存在")
    return user


@router.patch("/admin/users/{user_id}")
def update_user(
    user_id: UUID, body: UpdateUser, request: Request, identity: Identity = Depends(require_tenant_admin),
) -> dict:
    changes = body.model_dump(exclude_unset=True)
    if not changes or any(v is None and k != "department" for k, v in changes.items()):
        raise HTTPException(422, "请核对要修改的账号信息")
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        admin_ids = _lock_admins(conn, identity)
        user = _target(conn, identity.tenant_id, user_id)
        if user_id == identity.user_id and body.status == "disabled":
            raise HTTPException(409, "不能停用当前登录账号")
        if admin_ids == {user_id} and (body.status == "disabled" or body.is_tenant_admin is False):
            raise HTTPException(409, LAST_ADMIN)
        values = user | changes
        updated = conn.execute(
            f"""UPDATE app.users SET display_name = %s, department = %s, status = %s, is_tenant_admin = %s
                WHERE tenant_id = %s AND id = %s RETURNING {USER_COLUMNS}""",
            (values["display_name"], values["department"], values["status"], values["is_tenant_admin"],
             identity.tenant_id, user_id),
        ).fetchone()
        audit.write(
            conn, identity, None, "user", user_id, "edit", reason="管理员修改账号",
            payload={"before": {key: user[key] for key in changes}, "after": changes},
        )
    return updated


@router.post("/admin/users/{user_id}/reset-password")
def reset_password(
    user_id: UUID, body: ResetPassword, request: Request, identity: Identity = Depends(require_tenant_admin),
) -> dict:
    digest = _new_hash(body.new_password)
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        _lock_admins(conn, identity)
        user = _target(conn, identity.tenant_id, user_id)
        if not (user["email"] or "").strip():
            raise HTTPException(400, "该账号未设置邮箱")
        _save_password(conn, identity.tenant_id, user_id, _email(user["email"]), digest)
        conn.execute("SELECT app.auth_revoke_user_sessions(%s, %s)", (identity.tenant_id, user_id))
        audit.write(conn, identity, None, "user", user_id, "edit", reason="管理员重置密码")
    return {"ok": True}
