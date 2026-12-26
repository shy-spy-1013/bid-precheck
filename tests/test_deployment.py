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
