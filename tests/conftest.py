"""公共夹具。使用本机 Docker 的临时空库和独立桶（先启动服务并将开发库迁移到最新）。

每轮测试用随机编号新建两家测试企业，结束后删干净，不碰 db/seeds 里的开发数据。
超级用户连接只在测试里用来造数据和收尾。
"""

import json
import re
import subprocess
import uuid
from contextlib import ExitStack, closing
from urllib.parse import urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from bid_precheck.app import create_app
from bid_precheck.config import REPO_ROOT, Settings
from bid_precheck.db import Database
from bid_precheck.devtools.seed import seed, unseed
from bid_precheck.storage import ObjectStorage


def _env() -> dict:
    env = {}
    for line in (REPO_ROOT / ".env").read_text().splitlines():
        if line.strip() and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def _id() -> str:
    return str(uuid.uuid4())


@pytest.fixture(scope="session")
def isolated_services(tmp_path_factory):
    # 出队函数可以跨租户取任务。测试进程、线程与 CLI 子进程必须全部指向同一个空库。
    local = {"localhost", "127.0.0.1", "::1"}
    config = Settings()
    if config.db_host not in local or urlsplit(config.s3_endpoint_url()).hostname not in local:
        pytest.fail("集成测试只允许使用本机 PostgreSQL 和 SeaweedFS")
    db = subprocess.check_output(
        ["bash", "scripts/create_test_db.sh"], cwd=REPO_ROOT, text=True
    ).strip()
    if not re.fullmatch(r"bid_test_[0-9a-f]{32}", db):
        pytest.fail("无法确认临时库名称，停止测试")
    try:
        with pytest.MonkeyPatch.context() as env, ExitStack() as resources:
            env.setenv("DB_NAME", db)
            env.setenv("PDF_CACHE_DIR", str(tmp_path_factory.mktemp("worker-cache")))
            env.setenv("S3_BUCKET", db.replace("_", "-"))
            s3 = resources.enter_context(closing(ObjectStorage(Settings())))
            if s3.bucket != db.replace("_", "-"):
                pytest.fail("无法确认临时桶名称，停止测试")
            s3.client.create_bucket(Bucket=s3.bucket)
            try:
                yield db, s3.bucket
            finally:
                # 先取完所有分页，避免删除过程中分页位置变化导致漏删。
                pages = s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket)
                keys = [obj["Key"] for page in pages for obj in page.get("Contents", [])]
                for key in keys:
                    s3.client.delete_object(Bucket=s3.bucket, Key=key)
                s3.client.delete_bucket(Bucket=s3.bucket)
    finally:
        subprocess.run(
            ["docker", "compose", "exec", "-T", "db", "dropdb", "--force", "-U", "postgres", db],
            cwd=REPO_ROOT, check=True,
        )


@pytest.fixture(scope="session")
def superuser(isolated_services):
    s = Settings()
    with psycopg.connect(
        host=s.db_host, port=s.db_port, dbname=s.db_name, user="postgres",
        password=_env()["POSTGRES_PASSWORD"], row_factory=dict_row, autocommit=True,
    ) as conn:
        assert conn.execute("SELECT current_database() AS db").fetchone()["db"] == isolated_services[0]
        assert conn.execute("SELECT 1 FROM app.review_jobs LIMIT 1").fetchone() is None
        yield conn


@pytest.fixture(scope="session")
def data(superuser, tmp_path_factory):
    """A 公司：技术（只在 A1）、商务（A1 商务 + A2 管理员）；B 公司：管理员（B1）。"""
    ta, tb = _id(), _id()
    ua_tech, ua_biz, ub_admin = _id(), _id(), _id()
    pa1, pa2, pb1 = _id(), _id(), _id()
    d = {
        "tenants": [{"id": ta, "name": "测试甲"}, {"id": tb, "name": "测试乙"}],
        "users": [
            {"key": "a_tech", "id": ua_tech, "tenant_id": ta, "display_name": "甲技术", "email": f"{ua_tech}@example.test"},
            {"key": "a_biz", "id": ua_biz, "tenant_id": ta, "display_name": "甲商务", "email": f"{ua_biz}@example.test"},
            {"key": "b_admin", "id": ub_admin, "tenant_id": tb, "display_name": "乙管理员", "email": f"{ub_admin}@example.test"},
        ],
        "projects": [
            {"id": pa1, "tenant_id": ta, "name": "甲项目1", "created_by": ua_biz, "bid_deadline": "2027-01-15T09:30:00+08:00"},
            {"id": pa2, "tenant_id": ta, "name": "甲项目2", "created_by": ua_biz, "bid_deadline": None},
            {"id": pb1, "tenant_id": tb, "name": "乙项目1", "created_by": ub_admin, "bid_deadline": "2027-01-08T10:00:00+08:00"},
        ],
        "members": [
            {"tenant_id": ta, "project_id": pa1, "user_id": ua_tech, "role": "tech"},
            {"tenant_id": ta, "project_id": pa1, "user_id": ua_biz, "role": "commercial"},
            {"tenant_id": ta, "project_id": pa2, "user_id": ua_biz, "role": "admin"},
            {"tenant_id": tb, "project_id": pb1, "user_id": ub_admin, "role": "admin"},
        ],
    }
    path = tmp_path_factory.mktemp("seed") / "identities.json"
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    seed(superuser, d)
    d["_file"] = path
    d["ids"] = dict(ta=ta, tb=tb, ua_tech=ua_tech, ua_biz=ua_biz, ub_admin=ub_admin, pa1=pa1, pa2=pa2, pb1=pb1)
    yield d
    unseed(superuser, d)
    # 对象存储里这两家测试企业的文件也删掉
    with closing(ObjectStorage(Settings())) as s3:
        for t in (ta, tb):
            for page in s3.client.get_paginator("list_objects_v2").paginate(Bucket=s3.bucket, Prefix=f"tenants/{t}/"):
                for o in page.get("Contents", []):
                    s3.client.delete_object(Bucket=s3.bucket, Key=o["Key"])


@pytest.fixture(scope="session")
def dev_settings(data):
    return Settings(app_env="dev", dev_identity_switch=True, dev_identities_file=data["_file"])


@pytest.fixture
def client(dev_settings):
    with TestClient(create_app(dev_settings)) as c:
        yield c


def login(client: TestClient, key: str) -> None:
    r = client.post("/api/dev/switch", json={"key": key})
    assert r.status_code == 200, r.text


@pytest.fixture
def worker_db(dev_settings):
    s = Settings(
        app_env="dev",
        dev_identity_switch=True,
        dev_identities_file=dev_settings.dev_identities_file,
        app_worker_password=_env()["APP_WORKER_PASSWORD"],
    )
    db = Database(s.worker_conninfo(), min_size=1, max_size=6, name="test-worker")
    db.open()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def stage_db(dev_settings, superuser, data):
    settings = Settings(app_worker_password=_env()["APP_WORKER_PASSWORD"])
    db = Database(settings.worker_conninfo(), min_size=1, max_size=2, name="stage1-test")
    db.open()
    try:
        yield db
    finally:
        db.close()
        # 仅清理隔离库里本夹具企业的拆解任务，其他对象由 data 和 isolated_services 清理。
        superuser.execute("DELETE FROM app.tender_jobs WHERE tenant_id=%s", (data["ids"]["ta"],))
