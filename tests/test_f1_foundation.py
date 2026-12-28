"""F1 后端骨架：启动保护、身份、项目权限、租户隔离、调用追踪。"""

import json
import logging
from uuid import UUID

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from bid_precheck.app import UnsafeConfigError, create_app
from bid_precheck.authz import require_project_role
from bid_precheck.config import Settings
from bid_precheck.db import Database
from bid_precheck.identity import DEV_IDENTITY_COOKIE, load_identity

from .conftest import login


# ---------- 启动保护 ----------

def test_默认配置是正式环境且切换身份关闭(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("DEV_IDENTITY_SWITCH", raising=False)
    s = Settings()
    assert s.app_env == "prod"
    assert s.dev_identity_switch is False


def test_正式环境打开切换身份时拒绝启动():
    with pytest.raises(UnsafeConfigError):
        create_app(Settings(app_env="prod", dev_identity_switch=True))


def test_正式配置下没有切换身份接口且业务接口一律401(isolated_services):
    with TestClient(create_app(Settings(app_env="prod", dev_identity_switch=False))) as c:
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/dev/identities").status_code == 404
        assert c.post("/api/dev/switch", json={"key": "a_tech"}).status_code == 404
        assert c.get("/api/projects").status_code == 401


# ---------- 身份 ----------

def test_没选身份时401(client):
    assert client.get("/api/me").status_code == 401


def test_切换身份后能看到自己是谁(client, data):
    login(client, "a_tech")
    me = client.get("/api/me").json()
    assert me["user_id"] == data["ids"]["ua_tech"]
    assert me["tenant_id"] == data["ids"]["ta"]


def test_不存在的测试身份404(client):
    assert client.post("/api/dev/switch", json={"key": "nobody"}).status_code == 404


def test_伪造cookie把乙公司用户挂到甲公司名下时401(client, data):
    ids = data["ids"]
    client.cookies.set(DEV_IDENTITY_COOKIE, f'{ids["ta"]}:{ids["ub_admin"]}')
    assert client.get("/api/me").status_code == 401


def test_格式不对的cookie401(client):
    client.cookies.set(DEV_IDENTITY_COOKIE, "not-a-uuid")
    assert client.get("/api/me").status_code == 401


def test_停用的用户401(client, data, superuser):
    login(client, "a_tech")
    superuser.execute("UPDATE app.users SET status = 'disabled' WHERE id = %s", (data["ids"]["ua_tech"],))
    try:
        assert client.get("/api/me").status_code == 401
    finally:
        superuser.execute("UPDATE app.users SET status = 'active' WHERE id = %s", (data["ids"]["ua_tech"],))


def test_企业停用后已有身份也返回401(client, data, superuser):
    login(client, "a_tech")
    tenant = data["ids"]["ta"]
    superuser.execute("UPDATE app.tenants SET status = 'suspended' WHERE id = %s", (tenant,))
    try:
        assert client.get("/api/me").status_code == 401
    finally:
        superuser.execute("UPDATE app.tenants SET status = 'active' WHERE id = %s", (tenant,))
    assert client.get("/api/me").status_code == 200


# ---------- 项目权限（应用层） ----------

def test_项目列表只列自己是成员的项目(client, data, superuser):
    ids = data["ids"]
    # 其他用例可在同一临时库内新建项目。校验所有成员关系，不能只过滤出预置项目。
    for key, user_id in (("a_tech", ids["ua_tech"]), ("a_biz", ids["ua_biz"])):
        expected = superuser.execute(
            "SELECT project_id, role FROM app.project_members WHERE tenant_id=%s AND user_id=%s",
            (ids["ta"], user_id),
        ).fetchall()
        login(client, key)
        response = client.get("/api/projects")
        assert response.status_code == 200
        rows = response.json()
        assert sorted((p["id"], p["my_role"]) for p in rows) == sorted(
            (str(p["project_id"]), p["role"]) for p in expected
        )
        assert [p["bid_deadline"] is None for p in rows] == sorted(p["bid_deadline"] is None for p in rows)
        seeded = [(p["id"], p["my_role"]) for p in rows if p["id"] in (ids["pa1"], ids["pa2"], ids["pb1"])]
        if key == "a_tech":
            assert seeded == [(ids["pa1"], "tech")]
        else:
            assert seeded == [(ids["pa1"], "commercial"), (ids["pa2"], "admin")]


def test_同公司但不是成员的项目404(client, data):
    login(client, "a_tech")
    r = client.get(f'/api/projects/{data["ids"]["pa2"]}')
    assert r.status_code == 404


def test_别家公司的项目404(client, data):
    login(client, "a_tech")
    assert client.get(f'/api/projects/{data["ids"]["pb1"]}').status_code == 404


def test_成员能看自己的项目(client, data):
    login(client, "b_admin")
    r = client.get(f'/api/projects/{data["ids"]["pb1"]}')
    assert r.status_code == 200
    assert r.json()["my_role"] == "admin"


@pytest.mark.parametrize("user", ["ua_tech", "ua_biz"])
def test_技术和商务做负责人专属操作时403(client, data, user):
    ids = data["ids"]
    db = client.app.state.db
    identity = load_identity(db, UUID(ids["ta"]), UUID(ids[user]))
    with db.tenant_tx(identity.tenant_id) as conn:
        with pytest.raises(HTTPException) as error:
            require_project_role(conn, identity, UUID(ids["pa1"]), allowed=frozenset({"admin"}))
        assert error.value.status_code == 403


# ---------- 租户隔离（数据库层，绕开应用层直接查） ----------

def test_数据库层甲公司查乙公司项目拿到0行(dev_settings, data):
    ids = data["ids"]
    with psycopg.connect(dev_settings.web_conninfo(), row_factory=dict_row) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (ids["ta"],))
            # 故意不写 tenant_id 条件，只靠行级安全
            assert conn.execute("SELECT * FROM app.projects WHERE id = %s", (ids["pb1"],)).fetchall() == []
            seen = {r["tenant_id"] for r in conn.execute("SELECT tenant_id FROM app.projects").fetchall()}
            assert str(ids["tb"]) not in {str(t) for t in seen}
        with conn.transaction():
            # 没设租户：一行都看不到（失败关闭）
            assert conn.execute("SELECT count(*) AS n FROM app.projects").fetchone()["n"] == 0


def test_事务结束后租户设置不会被连接池带给下一个请求(dev_settings, data):
    db = Database(dev_settings.web_conninfo(), min_size=1, max_size=1)  # 只有 1 条连接，保证复用的是同一条
    db.open()
    try:
        with db.tenant_tx(data["ids"]["ta"]) as conn:
            assert str(conn.execute("SELECT app.current_tenant_id() AS t").fetchone()["t"]) == data["ids"]["ta"]
        with db.pool.connection() as conn:
            assert conn.execute("SELECT app.current_tenant_id() AS t").fetchone()["t"] is None
    finally:
        db.close()


# ---------- 调用追踪 ----------

def test_每个请求有追踪号且数据库事务挂在请求下面(client, data, caplog):
    login(client, "a_tech")
    caplog.set_level(logging.INFO, logger="bid_precheck.trace")
    caplog.clear()
    r = client.get(f'/api/projects/{data["ids"]["pa1"]}')
    assert r.status_code == 200
    trace_id = r.headers["X-Trace-Id"]
    assert len(trace_id) == 32

    spans = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == "bid_precheck.trace"]
    mine = [s for s in spans if s["trace_id"] == trace_id]
    http = [s for s in mine if s["name"] == "http.request"]
    assert len(http) == 1
    assert http[0]["attributes"]["status_code"] == 200
    assert http[0]["attributes"]["user_id"] == data["ids"]["ua_tech"]
    db_spans = [s for s in mine if s["name"] == "db.tenant_tx"]
    assert db_spans and all(s["parent_span_id"] == http[0]["span_id"] for s in db_spans)

    # 不记个人信息
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "甲技术" not in text and "@example.test" not in text


def test_参数不合法时也带追踪号(client):
    # 路径参数不是合法编号：FastAPI 返回 422，请求本身照常记录
    login(client, "a_tech")
    r = client.get("/api/projects/not-a-uuid")
    assert r.status_code == 422
    assert "X-Trace-Id" in r.headers


def test_未捕获异常500带同一追踪号且记录错误和堆栈(dev_settings, caplog):
    app = create_app(dev_settings)

    @app.get("/test-error")
    def fail_request():
        raise RuntimeError("private-test-marker")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/test-error")
    assert r.status_code == 500
    assert r.json() == {"detail": "系统出错，请稍后重试"}
    trace_id = r.headers["X-Trace-Id"]
    assert len(trace_id) == 32
    spans = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == "bid_precheck.trace"]
    (http,) = [s for s in spans if s["name"] == "http.request"]
    assert http["trace_id"] == trace_id
    assert http["status"] == "error" and http["error"] == "RuntimeError"
    assert http["attributes"]["status_code"] == 500
    assert any(rec.levelno == logging.ERROR and trace_id in rec.getMessage() and "fail_request" in rec.getMessage()
               for rec in caplog.records)
    assert "private-test-marker" not in caplog.text + r.text
    assert "RuntimeError" not in r.text


def test_测试进程与应用角色使用本轮独立空库和临时桶(isolated_services, dev_settings, superuser):
    db_name, bucket = isolated_services
    assert db_name.startswith("bid_test_") and bucket == db_name.replace("_", "-")
    assert dev_settings.s3_bucket == Settings().s3_bucket == bucket
    for dsn in (dev_settings.web_conninfo(), dev_settings.worker_conninfo()):
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT current_database()").fetchone()[0] == db_name
    assert superuser.execute("SELECT count(*) AS n FROM app.tenants").fetchone()["n"] == 2
