"""部署配置和 S3 签名回归。不读取本机 .env，不连接数据库或对象存储。"""

from urllib.parse import parse_qs, urlsplit

import pytest
from psycopg.conninfo import conninfo_to_dict

from bid_precheck.config import Settings
from bid_precheck.storage import ObjectStorage


@pytest.fixture
def settings(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("S3_ACCESS_KEY", "test-key")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret")
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    return lambda: Settings(_env_file=None)


@pytest.mark.parametrize("role, other", [("web", "worker"), ("worker", "web")])
def test_service_requires_only_its_own_db_password(settings, monkeypatch, role, other):
    monkeypatch.setenv(f"APP_{role.upper()}_PASSWORD", "test-password")
    monkeypatch.setenv("DB_HOST", "db")
    config = settings()
    assert config.app_env == "prod" and not config.dev_identity_switch
    info = conninfo_to_dict(getattr(config, f"{role}_conninfo")())
    assert (info["user"], info["host"], info["password"]) == (f"app_{role}", "db", "test-password")
    with pytest.raises(RuntimeError, match=f"APP_{other.upper()}_PASSWORD"):
        getattr(config, f"{other}_conninfo")()


@pytest.mark.parametrize("public", [None, "", "  "])
@pytest.mark.parametrize("endpoint", [None, "https://oss-cn-hangzhou.aliyuncs.com"])
def test_presign_defaults_to_existing_endpoint(settings, monkeypatch, public, endpoint):
    monkeypatch.setenv("APP_WEB_PASSWORD", "test")
    if endpoint is not None:
        monkeypatch.setenv("S3_ENDPOINT", endpoint)
    if public is not None:
        monkeypatch.setenv("S3_PUBLIC_ENDPOINT", public)
    storage = ObjectStorage(settings())
    assert storage.presign_client is storage.client
    assert storage.presign_get("doc.pdf", "原件.pdf").startswith(
        (endpoint or "http://127.0.0.1:8333") + "/test-bucket/doc.pdf?"
    )


def test_presign_signs_browser_host_without_changing_internal_client(settings, monkeypatch):
    monkeypatch.setenv("APP_WEB_PASSWORD", "test")
    monkeypatch.setenv("S3_ENDPOINT", "http://s3:8333")
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT", "http://127.0.0.1:18333")
    monkeypatch.setenv("S3_REGION", "cn-hangzhou")
    monkeypatch.setenv("PRESIGN_EXPIRES_SECONDS", "90")
    storage = ObjectStorage(settings())
    assert storage.client.meta.endpoint_url == "http://s3:8333"
    assert storage.presign_client is not storage.client
    # 记录 SDK 签名前看到的主机，防止先签内网地址再替换域名。
    hosts = []
    storage.presign_client.meta.events.register(
        "before-sign.s3.GetObject", lambda request, **kw: hosts.append(urlsplit(request.url).netloc)
    )
    url = urlsplit(storage.presign_get("folder/doc.pdf", "原件.pdf"))
    assert hosts == [url.netloc] == ["127.0.0.1:18333"]
    assert url.path == "/test-bucket/folder/doc.pdf"
    query = parse_qs(url.query)
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-SignedHeaders"] == ["host"]
    assert query["X-Amz-Credential"][0].endswith("/cn-hangzhou/s3/aws4_request")
    assert query["X-Amz-Expires"] == ["90"]
    assert query["X-Amz-Signature"][0]
    assert query["response-content-type"] == ["application/pdf"]
    assert query["response-content-disposition"] == ["inline; filename*=UTF-8''%E5%8E%9F%E4%BB%B6.pdf"]


@pytest.mark.parametrize("key", [None, "", "   "])
@pytest.mark.parametrize("concurrency", [1, 2])
def test_生产漏配模型在领单前拒绝启动(settings, key, concurrency):
    from bid_precheck.app import UnsafeConfigError
    from bid_precheck.worker import run_worker_pool

    config = settings().model_copy(update=dict(llm_api_key=key, worker_concurrency=concurrency))
    assert not config.worker_parse_only
    with pytest.raises(UnsafeConfigError, match="合规核查模型"):
        run_worker_pool(config)


@pytest.mark.parametrize("env,key,parse_only", [
    ("dev", " ", False), ("prod", None, True), ("prod", "test", True), ("prod", "test", False),
])
def test_默认槽位解析与模型处理器隔离(settings, monkeypatch, env, key, parse_only):
    from threading import Event
    from unittest.mock import Mock
    from bid_precheck import worker

    config = settings().model_copy(update=dict(app_env=env, worker_concurrency=1, worker_parse_only=parse_only,
                                              llm_api_key=key, app_worker_password="test"))
    stop, slots = Event(), []
    real_handlers = Mock()
    monkeypatch.setattr(worker, "Database", Mock())
    monkeypatch.setattr(worker, "OpenAICompatibleModelClient", Mock())
    monkeypatch.setattr(worker, "make_stage3_handlers", Mock(return_value=real_handlers))

    def serve(slot, event, **kwargs):
        slots.append(slot)
        event.set()

    monkeypatch.setattr(worker.ReviewWorker, "run_forever", serve)
    worker.run_worker_pool(config, stop_event=stop)
    slot, = slots
    if key == "test" and not parse_only:
        assert slot.handlers is real_handlers and slot.tender_model_client is not None
        worker.make_stage3_handlers.assert_called_once()
    else:
        worker.OpenAICompatibleModelClient.assert_not_called()
        assert slot.handlers.parse_page is not worker.fake_parse_page and slot.tender_model_client is None
        for handler in (slot.handlers.check_checkpoint, slot.handlers.check_quotes):
            with pytest.raises(worker.JobPermanentError, match="系统尚未配置合规核查模型，请联系管理员"):
                handler(None)


def test_worker_environment_whitelist():
    import yaml
    from bid_precheck.config import REPO_ROOT

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    assert all("env_file" not in service for service in services.values())
    env = services["worker"]["environment"]
    excluded = {
        # Web 身份、认证、上传与浏览器签名
        "DEV_IDENTITY_SWITCH", "DEV_IDENTITIES_FILE", "SESSION_COOKIE_SECURE", "SESSION_TTL_SECONDS",
        "AUTH_MAX_FAILED_ATTEMPTS", "AUTH_LOCKOUT_MINUTES", "APP_WEB_PASSWORD", "DB_POOL_MIN",
        "DB_POOL_MAX", "S3_PUBLIC_ENDPOINT", "PRESIGN_EXPIRES_SECONDS", "UPLOAD_MAX_BYTES",
        # 内网固定 db:5432/bid_precheck 和 S3_ENDPOINT，宿主机映射端口不适用
        "DB_NAME", "DB_PORT", "S3_HOST", "S3_PORT",
    }
    for name in ("APP_WEB_PASSWORD", "POSTGRES_PASSWORD", "APP_OWNER_PASSWORD", "PURGE_CATALOG_DSN"):
        assert name not in str(env)
    assert set(env) == {name.upper() for name in Settings.model_fields} - excluded
    assert env["DB_HOST"] == "db" and env["S3_ENDPOINT"] == "http://s3:8333"
    assert env["PDF_CACHE_DIR"] == "/var/cache/bid-precheck"
    for name in env.keys() - {"APP_ENV", "DB_HOST", "S3_ENDPOINT", "S3_ACCESS_KEY", "S3_SECRET_KEY",
                              "S3_BUCKET", "APP_WORKER_PASSWORD", "PDF_CACHE_DIR"}:
        assert env[name] is None, name


def test_worker_fingerprint_is_effective_and_redacted(settings):
    import hashlib
    import json

    config = settings().model_copy(update=dict(llm_reasoning_effort="low", worker_concurrency=12))
    result = config.worker_config_fingerprint()
    safe = result["config"]
    assert safe["stage3_quote_reasoning_effort"] == "low" and safe["stage3_yellow_batch_size"] == 6
    assert safe["worker_pool_max"] == 14
    assert result["sha256"] == hashlib.sha256(json.dumps(safe, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    secrets = {name: "postgres://private:secret@host" for name in Settings.model_fields
               if name.endswith(("_key", "_password", "_url", "_endpoint"))}
    assert config.model_copy(update=secrets).worker_config_fingerprint() == result
    assert not set(safe) & secrets.keys()
    assert config.model_copy(update={"stage3_vector_rrf_weight": 0}).worker_config_fingerprint()["sha256"] != result["sha256"]


@pytest.mark.parametrize("env,secure,warn", [("prod", False, True), ("prod", True, False), ("dev", False, False)])
def test_cookie_startup_warning(settings, caplog, env, secure, warn):
    from bid_precheck.app import check_startup_safety

    check_startup_safety(settings().model_copy(update=dict(app_env=env, session_cookie_secure=secure)))
    assert ("SESSION_COOKIE_SECURE=true" in caplog.text) == warn
