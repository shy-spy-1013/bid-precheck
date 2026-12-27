"""F6 前端静态资源托管、项目推导进度、要点表查看与开发期辅助接口测试。"""

import io
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from bid_precheck.app import create_app
from bid_precheck.config import Settings
from bid_precheck.db import Database
from bid_precheck.pdf_cache import PdfDiskCache
from bid_precheck.pdf_parser import make_native_parse_handler
from bid_precheck.storage import ObjectStorage
from bid_precheck.worker import JobHandlers, ReviewWorker

from .conftest import login
from .test_f4_pdf_parser import _make_text_page

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "bid_precheck" / "static"


def _make_pdf_bytes(text: str = "Tender Clause", *, scanned: bool = False) -> bytes:
    w = PdfWriter()
    if scanned:
        _make_text_page(w, [], image_rect=(40, 60, 540, 740))
    else:
        _make_text_page(w, [(80, 600, text, 12)])
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_static_frontend_served_and_clean_frontline_copy():
    # 静态文件无需连接数据库或存储，跳过服务启动周期。
    client = TestClient(create_app(Settings(_env_file=None, app_web_password="test",
                                            s3_access_key="test", s3_secret_key="test",
                                            dev_identity_switch=False)))
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert root_resp.headers.get("cache-control") == "no-cache"
    assert "text/html" in root_resp.headers["content-type"]
    assert "/static/js/main.js" in root_resp.text
    assert "/static/styles.css" in root_resp.text
    assert "/static/css/app.css" in root_resp.text
    assert "/static/css/workbench.css" in root_resp.text
    assert "/static/js/appearance.js" in root_resp.text
    expected_assets = [
        "/static/mark.svg",
        "/static/review.svg",
        "/static/css/workbench.css",
        "/static/js/appearance.js",
        "/static/js/motion.js",
        "/static/css/app.css",
        "/static/styles.css",
        "/static/js/main.js",
        "/static/js/api.js",
        "/static/js/ui.js",
        "/static/js/pages/projects.js",
        "/static/js/pages/new_project.js",
        "/static/js/pages/project_detail.js",
        "/static/js/pages/checkpoints.js",
        "/static/js/pages/addendum.js",
        "/static/js/pages/outline.js",
        "/static/js/pages/run_progress.js",
        "/static/js/pages/run_results.js",
        "/static/js/pages/project_settings.js",
    ]
    for path in expected_assets:
        r = client.get(path)
        assert r.status_code == 200, f"Static asset {path} failed with {r.status_code}"
        assert r.headers.get("cache-control") == "no-cache", path
        if path == "/static/js/pages/checkpoints.js":
            revalidated = client.get(path, headers={"If-None-Match": r.headers["etag"]})
            assert revalidated.status_code == 304
            assert revalidated.headers.get("cache-control") == "no-cache"

    # 一线投标人员用语核对：界面文案不得露出内部术语（含注释在内扫描全文）
    forbidden_terms = ("终审", "补遗", "留痕", "核查失败", "Fast Fail", "租约", "内容指纹", "批次", "归一化位置框", "第 8 页", "要点标尺")
    for file_path in (p for p in STATIC_DIR.rglob("*") if p.suffix in {".html", ".js", ".css"}):
        content = file_path.read_text(encoding="utf-8")
        for term in forbidden_terms:
            assert term not in content, f"{file_path.name} 包含禁止的内部术语：{term}"


def test_prod_config_hides_dev_seed_endpoint_and_keeps_auth_401(isolated_services):
    with TestClient(create_app(Settings(app_env="prod", dev_identity_switch=False))) as prod_client:
        assert prod_client.get("/").status_code == 200
        assert prod_client.get("/api/dev/identities").status_code == 404
        assert prod_client.post(f"/api/dev/projects/{uuid.uuid4()}/seed-checkpoint-set", json={}).status_code == 404
        assert prod_client.get("/api/projects").status_code == 401


def test_projects_list_derived_progress_and_tenant_isolation(
    client: TestClient, dev_settings: Settings, superuser, data
):
    login(client, "a_biz")
    proj = client.post(
        "/api/projects",
        json={"name": f"F6推导-{uuid.uuid4().hex[:6]}", "bid_deadline": "2027-02-01T09:00:00+08:00"},
    ).json()
    pid = proj["id"]

    # 1. 新建后：招标文件未传、要点表未生成、最近检查为空
    listed0 = next(x for x in client.get("/api/projects").json() if x["id"] == pid)
    assert listed0["tender_batch"] is None
    assert listed0["latest_checkpoint_set"] is None
    assert listed0["latest_review_run"] is None

    # 2. 上传并封存招标文件
    tb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "tender_init"}).json()
    assert (
        client.put(
            f"/api/batches/{tb['id']}/documents",
            content=_make_pdf_bytes("Tender Requirements"),
            headers={"X-File-Name": quote("招标文件.pdf")},
        ).status_code
        == 201
    )
    assert client.post(f"/api/batches/{tb['id']}/seal").status_code == 200

    # 3. 开发期生成草稿要点表（带限价，使假报价诚实报 1 条 red check_failed，用于核对 check_failed 分桶）
    seed_res = client.post(
        f"/api/dev/projects/{pid}/seed-checkpoint-set",
        json={"locked": False, "with_ceiling": True},
    )
    assert seed_res.status_code == 201, seed_res.text
    cp_set_id = seed_res.json()["id"]
    assert "385 万元" in superuser.execute(
        "SELECT summary FROM app.checkpoints WHERE checkpoint_set_id=%s AND code='CP-001'", (cp_set_id,)
    ).fetchone()["summary"]

    # 4. 上传并封存投标文件，用 skip_stage1 发起检查并由真 Worker 跑完
    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    assert (
        client.put(
            f"/api/batches/{bb['id']}/documents",
            content=_make_pdf_bytes("Bid Response"),
            headers={"X-File-Name": quote("投标文件.pdf")},
        ).status_code
        == 201
    )
    assert client.post(f"/api/batches/{bb['id']}/seal").status_code == 200

    run_res = client.post(
        f"/api/projects/{pid}/review-runs",
        json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_set_id, "entry_mode": "skip_stage1"},
    )
    assert run_res.status_code == 201, run_res.text

    worker_db = Database(dev_settings.worker_conninfo(), 1, 4, name="f6-projects-worker")
    worker_db.open()
    storage = ObjectStorage(dev_settings)
    cache = PdfDiskCache(storage)
    try:
        w = ReviewWorker(
            worker_db,
            worker_id="f6-test-w1",
            handlers=JobHandlers(parse_page=make_native_parse_handler(storage, cache, dev_settings)),
        )
        while w.run_once():
            pass
    finally:
        cache.close()
        worker_db.close()

    # 5. 验证首页接口推导出完整真实进度与隔离的 findings_summary
    listed1 = next(x for x in client.get("/api/projects").json() if x["id"] == pid)
    assert listed1["tender_batch"]["status"] == "sealed"
    assert listed1["tender_batch"]["doc_count"] == 1
    assert listed1["tender_batch"]["total_pages"] == 1
    assert listed1["latest_checkpoint_set"]["status"] == "frozen_unlocked"
    assert listed1["latest_checkpoint_set"]["checkpoint_count"] == 3
    lr = listed1["latest_review_run"]
    assert lr["status"] == "completed"
    assert lr["checkpoint_set_was_locked_at_submit"] is False
    assert lr["findings_summary"] == {"red": 0, "yellow": 0, "need_human": 0, "check_failed": 1}

    # 非成员与跨租户均不可见
    login(client, "a_tech")
    assert all(x["id"] != pid for x in client.get("/api/projects").json())
    login(client, "b_admin")
    assert all(x["id"] != pid for x in client.get("/api/projects").json())


def test_checkpoint_sets_api_and_dev_seed_boundaries(client: TestClient, superuser, data):
    login(client, "a_biz")
    formal = client.post("/api/projects", json={"name": f"F6要点-{uuid.uuid4().hex[:6]}"}).json()
    fpid = formal["id"]
    drill = client.post("/api/projects", json={"name": f"F6演练-{uuid.uuid4().hex[:6]}", "is_drill": True}).json()
    dpid = drill["id"]

    # 1. 正式项目未封存招标文件前不能 seed
    assert client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={}).status_code == 409

    # 2. 演练项目无需招标文件即可 seed
    d_seed = client.post(f"/api/dev/projects/{dpid}/seed-checkpoint-set", json={"locked": False})
    assert d_seed.status_code == 201
    assert d_seed.json()["checkpoint_count"] == 3
    assert "385 万元" not in superuser.execute(
        "SELECT summary FROM app.checkpoints WHERE checkpoint_set_id=%s AND code='CP-001'", (d_seed.json()["id"],)
    ).fetchone()["summary"]

    # 3. 已有草稿时再 seed 被 409 拒绝
    assert client.post(f"/api/dev/projects/{dpid}/seed-checkpoint-set", json={}).status_code == 409

    # 4. 封存招标文件后，seed 草稿 -> 冻结后 -> 可再 seed 已锁定第 2 版
    tb = client.post(f"/api/projects/{fpid}/batches", json={"batch_type": "tender_init"}).json()
    client.put(
        f"/api/batches/{tb['id']}/documents",
        content=_make_pdf_bytes("Tender Page"),
        headers={"X-File-Name": "tender.pdf"},
    )
    client.post(f"/api/batches/{tb['id']}/seal")

    s1 = client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={"locked": False})
    assert s1.status_code == 201
    assert s1.json()["version_no"] == 1
    assert s1.json()["status"] == "draft"

    # 模拟 skip_stage1 冻结后，再生成第 2 版已锁定
    superuser.execute(
        "UPDATE app.checkpoint_sets SET status = 'frozen_unlocked' WHERE tenant_id = %s AND id = %s",
        (data["ids"]["ta"], s1.json()["id"]),
    )
    s2 = client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={"locked": True})
    assert s2.status_code == 201
    assert s2.json()["version_no"] == 2
    assert s2.json()["status"] == "locked"

    cp_list = client.get(f"/api/projects/{fpid}/checkpoint-sets")
    assert cp_list.status_code == 200
    versions = cp_list.json()
    assert [v["version_no"] for v in versions] == [2, 1]
    assert versions[0]["status"] == "locked"
    assert versions[1]["status"] == "superseded"

    # 5. 非成员与跨租户均回 404
    login(client, "a_tech")
    assert client.get(f"/api/projects/{fpid}/checkpoint-sets").status_code == 404
    assert client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={}).status_code == 404
    login(client, "b_admin")
    assert client.get(f"/api/projects/{fpid}/checkpoint-sets").status_code == 404
    assert client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={}).status_code == 404

    # 6. 结标清理后不能再 seed
    superuser.execute(
        "UPDATE app.projects SET purged_at = now() WHERE tenant_id = %s AND id = %s",
        (data["ids"]["ta"], fpid),
    )
    login(client, "a_biz")
    assert client.post(f"/api/dev/projects/{fpid}/seed-checkpoint-set", json={}).status_code == 409


def test_前端身份切换与检查交互():
    node = shutil.which("node")
    if not node:
        pytest.skip("无 Node，未执行原生 JavaScript 交互回归")
    version = subprocess.check_output([node, "-p", "process.versions.node"], text=True)
    if tuple(map(int, version.split(".")[:2])) < (22, 7):
        pytest.skip("原生 JavaScript 交互回归需要 Node 22.7 或更高版本")
    subprocess.run([node, "--test", str(Path(__file__).with_name("frontend_regression.mjs"))],
                   check=True, timeout=30)
