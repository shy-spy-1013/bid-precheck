"""真实数据库下的邮箱认证、会话与企业账号权限回归。"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from bid_precheck.app import create_app
from bid_precheck.auth_crypto import hash_password, hash_session_token
from bid_precheck.config import REPO_ROOT, Settings
from bid_precheck.devtools.seed import seed, unseed
from bid_precheck.identity import DEV_IDENTITY_COOKIE, SESSION_COOKIE

from .conftest import _env, login as switch

PASSWORD = "Initial-123!"
NEW = "Changed-123!"
USERS = "/api/admin/users"


@pytest.fixture(scope="module")
def digest():
    return hash_password(PASSWORD)


@pytest.fixture
def accounts(superuser, digest):
    tenants = [{"id": str(uuid4()), "name": name} for name in ("甲企业", "乙企业")]
    users = [
        {"id": str(uuid4()), "tenant_id": tenants[index]["id"], "email": f"{uuid4()}@example.test",
         "display_name": name, "is_tenant_admin": admin, "password_hash": digest}
        for index, name, admin in [(0, "甲管理员", True), (0, "甲成员", False), (1, "乙管理员", True)]
    ]
    data = {"tenants": tenants, "users": users, "projects": [], "members": []}
    seed(superuser, data)
    try:
        yield users
    finally:
        unseed(superuser, data)


@pytest.fixture
def prod(isolated_services):
    settings = Settings(app_env="prod", dev_identity_switch=False, session_cookie_secure=True,
                        session_ttl_seconds=3600, auth_max_failed_attempts=5)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        yield client


def login(client, email, password=PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def replay(client, token):
    return client.get("/api/me", headers={"Cookie": f"{SESSION_COOKIE}={token}"})


def test_prod_login_session_logout(prod, accounts, superuser):
    admin, _, _ = accounts
    assert prod.get("/api/projects").json() == {"detail": "请先登录"}
    result = login(prod, "  " + admin["email"].upper() + "\t")
    assert result.status_code == 200
    assert result.json() == prod.get("/api/me").json() == {
        "tenant_id": admin["tenant_id"], "tenant_name": "甲企业", "user_id": admin["id"],
        "display_name": admin["display_name"], "email": admin["email"], "is_tenant_admin": True,
    }
    header = result.headers["set-cookie"].lower()
    for attr in ("httponly", "samesite=lax", "secure", "max-age=3600", "path=/"):
        assert attr in header
    token = result.cookies[SESSION_COOKIE]
    row = superuser.execute("SELECT * FROM app.user_sessions WHERE user_id = %s", (admin["id"],)).fetchone()
    assert row["token_hash"] == hash_session_token(token) and token not in str(row)
    assert (row["expires_at"] - row["created_at"]).total_seconds() == 3600
    assert prod.get("/api/projects").status_code == 200
    assert prod.get("/api/dev/identities").status_code == 404
    assert prod.post("/api/dev/switch", json={"key": "a_tech"}).status_code == 404
    assert prod.post("/api/auth/logout").json() == {"ok": True}
    assert SESSION_COOKIE not in prod.cookies
    assert replay(prod, token).status_code == 401
    assert prod.post("/api/auth/logout").status_code == 200


def test_failed_attempts_and_expired_lock(prod, accounts, superuser):
    admin = accounts[0]
    missing = login(prod, "missing@example.test")
    assert missing.status_code == 401 and missing.json() == {"detail": "邮箱或密码错误"}
    for _ in range(5):
        result = login(prod, admin["email"], "wrong")
        assert result.status_code == 401 and result.json() == missing.json()
    locked = login(prod, admin["email"])
    assert locked.status_code == 429 and locked.json()["detail"] == "尝试次数过多，请稍后再试"
    superuser.execute("UPDATE app.user_credentials SET locked_until = now() - interval '1 second' WHERE user_id = %s",
                      (admin["id"],))
    assert login(prod, admin["email"], "wrong").status_code == 401
    query = "SELECT failed_attempts, locked_until FROM app.user_credentials WHERE user_id = %s"
    assert superuser.execute(query, (admin["id"],)).fetchone() == {"failed_attempts": 1, "locked_until": None}
    assert login(prod, admin["email"]).status_code == 200
    assert superuser.execute(query, (admin["id"],)).fetchone() == {"failed_attempts": 0, "locked_until": None}


def test_change_password_replaces_all_sessions(prod, accounts, superuser):
    user = accounts[1]
    first, second = [login(prod, user["email"]).cookies[SESSION_COOKIE] for _ in range(2)]
    path = "/api/auth/change-password"
    for old, new, code in [("wrong", NEW, 400), (PASSWORD, PASSWORD, 422), (PASSWORD, " " * 10, 422),
                           (PASSWORD, "short", 422)]:
        r = prod.post(path, json={"old_password": old, "new_password": new})
        assert r.status_code == code and old not in r.text and new not in r.text
    assert prod.post(path, json={"old_password": PASSWORD, "new_password": NEW}).json() == {"ok": True}
    current = prod.cookies[SESSION_COOKIE]
    assert current not in (first, second)
    assert prod.get("/api/me").status_code == 200
    assert replay(prod, first).status_code == replay(prod, second).status_code == 401
    assert login(prod, user["email"]).status_code == 401
    assert login(prod, user["email"], NEW).status_code == 200
    check_audit(superuser, user, ["用户修改密码"], [current, first, second])


def check_audit(conn, user, reasons, tokens):
    rows = conn.execute(
        """SELECT a.reason, a.action, a.project_id, p.before_after_json AS payload
           FROM app.audit_logs a LEFT JOIN app.audit_log_payloads p ON a.id = p.audit_log_id
           WHERE a.target_type = 'user' AND a.target_id = %s ORDER BY a.created_at""", (user["id"],)
    ).fetchall()
    assert [row["reason"] for row in rows] == reasons
    assert all(row["action"] == "edit" and row["project_id"] is None for row in rows)
    for secret in [PASSWORD, NEW, "$argon2", "password", *tokens, *map(hash_session_token, tokens)]:
        assert secret not in str(rows)
    return rows


def test_admin_lifecycle_and_audit(prod, accounts, superuser):
    admin, member, other = accounts
    token = login(prod, admin["email"]).cookies[SESSION_COOKIE]
    assert {row["id"] for row in prod.get(USERS).json()} == {admin["id"], member["id"]}
    body = {"email": other["email"].upper(), "password": PASSWORD, "display_name": "新增成员"}
    conflict = prod.post(USERS, json=body)
    assert conflict.status_code == 409 and conflict.json()["detail"] == "该邮箱已被注册"
    assert len(prod.get(USERS).json()) == 2
    body["email"] = f"  {uuid4()}@EXAMPLE.test "
    result = prod.post(USERS, json=body)
    assert result.status_code == 201 and PASSWORD not in result.text
    assert prod.post(USERS, json=body).status_code == 409
    user = result.json()
    assert user["email"] == body["email"].strip().lower() and not user["is_tenant_admin"]
    url = f"{USERS}/{user['id']}"
    change = {"department": "技术部", "display_name": "成员乙", "is_tenant_admin": True}
    updated = prod.patch(url, json=change).json()
    assert all(updated[k] == v for k, v in change.items())
    first = login(prod, user["email"]).cookies[SESSION_COOKIE]
    assert prod.get(USERS).status_code == 200
    auth = {"Cookie": f"{SESSION_COOKIE}={token}"}
    assert prod.patch(url, json={"status": "disabled"}, headers=auth).status_code == 200
    assert prod.get("/api/me").status_code == 401
    assert login(prod, user["email"]).status_code == 401
    assert prod.patch(url, json={"status": "active", "department": None}, headers=auth).json()["department"] is None
    assert replay(prod, first).status_code == 401
    second = login(prod, user["email"]).cookies[SESSION_COOKIE]
    assert prod.post(url + "/reset-password", json={"new_password": NEW}, headers=auth).status_code == 200
    assert replay(prod, second).status_code == 401
    assert login(prod, user["email"]).status_code == 401
    assert login(prod, user["email"], NEW).status_code == 200
    rows = check_audit(superuser, user, ["管理员新增账号"] + ["管理员修改账号"] * 3 + ["管理员重置密码"],
                       [token, first, second])
    assert set(rows[0]["payload"]) == {"email", "display_name", "department", "is_tenant_admin"}


def test_admin_boundaries(prod, accounts):
    admin, member, other = accounts
    body = {"email": other["email"], "password": PASSWORD, "display_name": "成员"}
    login(prod, member["email"])
    url = f"{USERS}/{admin['id']}"
    assert prod.get(USERS).status_code == 403
    assert prod.post(USERS, json=body).status_code == 403
    assert prod.patch(url, json={"department": "财务部"}).status_code == 403
    assert prod.post(url + "/reset-password", json={"new_password": NEW}).status_code == 403
    login(prod, admin["email"])
    external = f"{USERS}/{other['id']}"
    assert prod.patch(external, json={"status": "disabled"}).status_code == 404
    assert prod.post(external + "/reset-password", json={"new_password": NEW}).status_code == 404
    for change, detail in [({"status": "disabled"}, "不能停用当前登录账号"),
                           ({"is_tenant_admin": False}, "企业至少要保留一位在职管理员")]:
        result = prod.patch(url, json=change)
        assert result.status_code == 409 and result.json()["detail"] == detail
    for change in ({"status": None}, {"is_tenant_admin": None}, {"email": member["email"]},
                   {"display_name": "   "}, {"password": PASSWORD}, {}):
        r = prod.patch(url, json=change)
        assert r.status_code == 422 and PASSWORD not in r.text


def test_concurrent_self_demotions(prod, accounts, superuser):
    first, second, _ = accounts
    login(prod, first["email"])
    assert prod.patch(f"{USERS}/{second['id']}", json={"is_tenant_admin": True}).status_code == 200
    tokens = [login(prod, user["email"]).cookies[SESSION_COOKIE] for user in (first, second)]

    def demote(i):
        return prod.patch(f"{USERS}/{accounts[i]['id']}", json={"is_tenant_admin": False},
                          headers={"Cookie": f"{SESSION_COOKIE}={tokens[i]}"}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(demote, [0, 1])) == [200, 409]
    assert superuser.execute(
        "SELECT count(*) AS n FROM app.users WHERE tenant_id = %s AND status = 'active' AND is_tenant_admin",
        (first["tenant_id"],),
    ).fetchone()["n"] == 1


def test_dev_priority_logout_and_missing_credentials(client, accounts, data):
    switch(client, "a_tech")
    assert client.post("/api/auth/change-password", json={"old_password": PASSWORD, "new_password": NEW}
                       ).status_code == 400
    client.cookies.set(SESSION_COOKIE, "invalid", domain="testserver.local", path="/")
    assert client.get("/api/me").json()["user_id"] == data["ids"]["ua_tech"]
    logged_in = login(client, accounts[0]["email"])
    assert "secure" not in logged_in.headers["set-cookie"].lower()
    assert client.get("/api/me").json()["user_id"] == accounts[0]["id"]
    client.post("/api/auth/logout")
    assert SESSION_COOKIE not in client.cookies and DEV_IDENTITY_COOKIE not in client.cookies
    assert client.get("/api/me").status_code == 401


def test_suspended_tenant_and_invalid_input(prod, accounts, superuser):
    admin = accounts[0]
    login(prod, admin["email"])
    for body in ({"email": "bad address", "password": PASSWORD}, {"password": PASSWORD},
                 {"email": admin["email"], "password": [PASSWORD]}, {"email": "a@b c", "password": PASSWORD}):
        result = prod.post("/api/auth/login", json=body)
        assert result.status_code == 422 and PASSWORD not in result.text
    assert prod.post("/api/auth/login", content='{"password":"' + PASSWORD,
                     headers={"Content-Type": "application/json"}).status_code == 422
    superuser.execute("UPDATE app.tenants SET status = 'suspended' WHERE id = %s", (admin["tenant_id"],))
    assert prod.get("/api/me").status_code == 401
    result = login(prod, admin["email"])
    assert result.status_code == 401 and result.json()["detail"] == "邮箱或密码错误"
    assert SESSION_COOKIE not in result.cookies


def test_manage_users_cli(isolated_services, superuser, prod):
    database, _ = isolated_services
    assert database == Settings().db_name and database.startswith("bid_test_")
    env = {**os.environ, "DATABASE_URL": "", "DB_NAME": database, "POSTGRES_PASSWORD": _env()["POSTGRES_PASSWORD"],
           "TEST_ACCOUNT_PASSWORD": PASSWORD}

    def run(*args, ok=True):
        result = subprocess.run([sys.executable, "scripts/manage_users.py", *args], env=env, cwd=REPO_ROOT,
                                text=True, capture_output=True, timeout=25)
        output = result.stdout + result.stderr
        assert PASSWORD not in output and NEW not in output and "$argon2" not in output
        assert (result.returncode == 0) is ok
        return json.loads(result.stdout) if ok else None

    email, other = f"{uuid4()}@example.test", f"{uuid4()}@example.test"
    tenant = run("create-tenant", "--tenant-name", "临时企业", "--display-name", "管理员", "--email",
                 f" {email.upper()} ", "--password-env", "TEST_ACCOUNT_PASSWORD")
    try:
        assert login(prod, email).json()["is_tenant_admin"]
        member = run("create-user", "--tenant-id", tenant["tenant_id"], "--display-name", "成员", "--email",
                     other, "--password", PASSWORD)
        assert member["tenant_id"] == tenant["tenant_id"]
        assert not login(prod, other).json()["is_tenant_admin"]
        run("reset-password", "--email", other, "--password", "short", ok=False)
        assert prod.get("/api/me").status_code == 200
        env["DATABASE_URL"] = superuser.info.dsn
        env["PGPASSWORD"] = env["POSTGRES_PASSWORD"]
        run("reset-password", "--email", other.upper(), "--password", NEW)
        assert prod.get("/api/me").status_code == 401
        assert login(prod, other).status_code == 401
        assert login(prod, other, NEW).status_code == 200
    finally:
        unseed(superuser, {"tenants": [{"id": tenant["tenant_id"]}]})


def test_password_reset_during_login(prod, accounts, monkeypatch):
    from threading import Event

    from bid_precheck import auth_crypto

    admin, member, _ = accounts
    login(prod, admin["email"])
    verified, resume = Event(), Event()
    original = auth_crypto.verify_password

    def pause_after_verification(digest, password):
        matched = original(digest, password)
        verified.set()
        assert resume.wait(10)
        return matched

    monkeypatch.setattr(auth_crypto, "verify_password", pause_after_verification)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(login, prod, member["email"])
        try:
            assert verified.wait(10)
            result = prod.post(f"{USERS}/{member['id']}/reset-password", json={"new_password": NEW})
            assert result.status_code == 200
        finally:
            resume.set()
        assert pending.result().status_code == 401
    assert login(prod, member["email"], NEW).status_code == 200


def test_rehash_and_user_without_email(prod, accounts, superuser):
    from argon2 import PasswordHasher

    admin, member, _ = accounts
    old = PasswordHasher(time_cost=1).hash(PASSWORD)
    superuser.execute("UPDATE app.user_credentials SET password_hash = %s WHERE user_id = %s", (old, admin["id"]))
    assert login(prod, admin["email"]).status_code == 200
    digest = superuser.execute("SELECT password_hash FROM app.user_credentials WHERE user_id = %s",
                               (admin["id"],)).fetchone()["password_hash"]
    assert digest != old and PasswordHasher().verify(digest, PASSWORD)
    superuser.execute("DELETE FROM app.user_credentials WHERE user_id = %s", (member["id"],))
    superuser.execute("UPDATE app.users SET phone = '001', email = NULL WHERE id = %s", (member["id"],))
    assert prod.post(f"{USERS}/{member['id']}/reset-password", json={"new_password": NEW}).status_code == 400


def test_seed_dev_isolated(isolated_services, prod, superuser):
    db, _ = isolated_services
    assert db == Settings().db_name and db.startswith("bid_test_")
    data = json.loads((REPO_ROOT / "db/seeds/dev_identities.json").read_text())
    env = {**os.environ, "DB_NAME": db, "DEV_SEED_PASSWORD": PASSWORD, "APP_ENV": "prod",
           "DEV_IDENTITIES_FILE": str(REPO_ROOT / "db/seeds/dev_identities.json")}

    def run():
        return subprocess.run([sys.executable, "scripts/seed_dev.py"], env=env, cwd=REPO_ROOT, text=True,
                              capture_output=True, timeout=25)

    assert run().returncode != 0
    env["APP_ENV"] = "dev"
    try:
        for _ in range(2):
            result = run()
            assert result.returncode == 0 and PASSWORD not in result.stdout + result.stderr
        for user in data["users"]:
            assert login(prod, user["email"]).json()["is_tenant_admin"] == (user["key"] != "a_tech")
    finally:
        unseed(superuser, data)


def test_empty_session_settings(monkeypatch):
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "")
    monkeypatch.setenv("SESSION_TTL_SECONDS", "")
    settings = Settings()
    assert settings.session_cookie_secure is False and settings.session_ttl_seconds == 604800


def test_cookie_revocation_across_clients(prod, accounts):
    admin, member, _ = accounts
    with TestClient(create_app(prod.app.state.settings), base_url="https://testserver") as peer:
        result = login(prod, member["email"])
        flags = {value.strip().lower() for value in result.headers["set-cookie"].split(";")}
        assert {"secure", "httponly"} <= flags
        peer.cookies.update(result.cookies)
        assert peer.get("/api/me").status_code == 200
        assert prod.post("/api/auth/logout").status_code == 200
        assert peer.get("/api/me").status_code == 401
        assert login(peer, member["email"]).status_code == 200
        assert login(prod, member["email"]).status_code == 200
        assert prod.post("/api/auth/change-password", json={"old_password": PASSWORD, "new_password": NEW}).status_code == 200
        assert peer.get("/api/me").status_code == 401
        assert prod.get("/api/me").status_code == 200
        assert login(peer, admin["email"]).status_code == 200
        reset = f"{USERS}/{member['id']}/reset-password"
        assert peer.post(reset, json={"new_password": PASSWORD}).status_code == 200
        assert prod.get("/api/me").status_code == 401
