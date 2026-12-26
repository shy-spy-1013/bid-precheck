"""F5 可观测性与操作记录闭环：F4 Span 父子树防泄密、audit 主副表单向写入与只读查询接口。"""

import hashlib
import io
import json
import logging
import uuid
from urllib.parse import quote
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from bid_precheck import audit
from bid_precheck.config import Settings
from bid_precheck.db import Database
from bid_precheck.identity import Identity
from bid_precheck.pdf_cache import PdfDiskCache
from bid_precheck.pdf_parser import make_native_parse_handler
from bid_precheck.storage import ObjectStorage
from bid_precheck.worker import JobHandlers, ReviewWorker

from .conftest import login
from .test_f4_pdf_parser import _make_text_page, _seed_locked_checkpoint_set


class _TraceCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_f4_worker_span_tree_and_no_secret_leak(client: TestClient, dev_settings: Settings, superuser, data):
    """F4 页面解析时，s3.get / pdf.parse_page / db.tenant_tx 共用 worker.job 的 trace_id 且不泄漏敏感信息。"""
    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F5Span-{uuid.uuid4().hex[:6]}"}).json()
    pid = proj["id"]

    tb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "tender_init"}).json()
    tw = PdfWriter()
    _make_text_page(tw, [(80, 600, "Tender Clause", 12)])
    tbuf = io.BytesIO()
    tw.write(tbuf)
    assert (
        client.put(
            f"/api/batches/{tb['id']}/documents",
            content=tbuf.getvalue(),
            headers={"X-File-Name": quote("招标文件.pdf")},
        ).status_code
        == 201
    )
    assert client.post(f"/api/batches/{tb['id']}/seal").status_code == 200
    cp_set_id = _seed_locked_checkpoint_set(superuser, data["ids"]["ta"], pid, tb["id"], data["ids"]["ua_biz"])

    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    bw = PdfWriter()
    _make_text_page(bw, [(80, 600, "CONFIDENTIAL-PRICE-998877", 12)])
    bbuf = io.BytesIO()
    bw.write(bbuf)
    assert (
        client.put(
            f"/api/batches/{bb['id']}/documents",
            content=bbuf.getvalue(),
            headers={"X-File-Name": quote("绝密报价单-SECRET-FNAME.pdf")},
        ).status_code
        == 201
    )
    assert client.post(f"/api/batches/{bb['id']}/seal").status_code == 200

    assert (
        client.post(
            f"/api/projects/{pid}/review-runs",
            json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_set_id, "entry_mode": "formal"},
        ).status_code
        == 201
    )

    trace_logger = logging.getLogger("bid_precheck.trace")
    collector = _TraceCollector()
    collector.setFormatter(logging.Formatter("%(message)s"))
    prev_level = trace_logger.level
    trace_logger.addHandler(collector)
    trace_logger.setLevel(logging.INFO)

    worker_db = Database(dev_settings.worker_conninfo(), 1, 4, name="f5-span-worker")
    worker_db.open()
    storage = ObjectStorage(dev_settings)
    cache = PdfDiskCache(storage)
    try:
        worker = ReviewWorker(
            worker_db,
            worker_id="f5-span-w1",
            handlers=JobHandlers(parse_page=make_native_parse_handler(storage, cache, dev_settings)),
        )
        while worker.run_once():
            pass
    finally:
        cache.close()
        worker_db.close()
        trace_logger.removeHandler(collector)
        trace_logger.setLevel(prev_level)

    spans = [json.loads(line) for line in collector.lines]
    parse_jobs = [
        sp for sp in spans
        if sp["name"] == "worker.job" and sp["attributes"].get("job_type") == "parse_page"
    ]
    assert len(parse_jobs) == 1
    root = parse_jobs[0]

    s3_gets = [sp for sp in spans if sp["name"] == "s3.get"]
    parse_pages = [sp for sp in spans if sp["name"] == "pdf.parse_page"]
    assert len(s3_gets) == 1
    assert len(parse_pages) == 1

    assert s3_gets[0]["trace_id"] == root["trace_id"]
    assert s3_gets[0]["parent_span_id"] == root["span_id"]
    assert parse_pages[0]["trace_id"] == root["trace_id"]
    assert parse_pages[0]["parent_span_id"] == root["span_id"]

    db_children = [
        sp for sp in spans
        if sp["name"] == "db.tenant_tx" and sp["parent_span_id"] == root["span_id"]
    ]
    assert len(db_children) >= 2
    assert all(sp["trace_id"] == root["trace_id"] for sp in db_children)

    raw_log = "\n".join(collector.lines)
    for forbidden in ("CONFIDENTIAL-PRICE-998877", "SECRET-FNAME", "绝密报价单", "甲商务", "@example.test"):
        assert forbidden not in raw_log


def test_audit_main_payload_unidirectional_write_and_permissions(client: TestClient, dev_settings: Settings, superuser, data):
    """主副表单向写入 + 指纹对账 + 演练项目拒写 + app_web 禁改删操作记录。"""
    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F5Audit-{uuid.uuid4().hex[:6]}"}).json()
    drill = client.post("/api/projects", json={"name": f"F5Drill-{uuid.uuid4().hex[:6]}", "is_drill": True}).json()
    ta = UUID(data["ids"]["ta"])
    ua_biz = UUID(data["ids"]["ua_biz"])
    pid = UUID(proj["id"])
    drill_id = UUID(drill["id"])
    identity = Identity(tenant_id=ta, tenant_name="测试甲", user_id=ua_biz, display_name="甲商务")

    web_db = Database(dev_settings.web_conninfo(), 1, 2, name="f5-audit-web")
    web_db.open()
    worker_db = Database(dev_settings.worker_conninfo(), 1, 2, name="f5-audit-worker")
    worker_db.open()
    try:
        cp_id = uuid.uuid4()
        with web_db.tenant_tx(ta) as conn:
            audit_id = audit.write(
                conn,
                identity,
                pid,
                "checkpoint",
                cp_id,
                "edit",
                reason="核对条款修订",
                payload={"before": {"severity": "yellow"}, "after": {"severity": "red"}},
            )

        with worker_db.tenant_tx(ta) as conn:
            sys_audit_id = audit.write_system(
                conn,
                ta,
                pid,
                "project",
                pid,
                "data_purge",
                reason="结标自动清理测试",
                payload={"purged": True},
            )

        main_row = superuser.execute(
            "SELECT reason, payload_sha256, operator_id FROM app.audit_logs WHERE id = %s",
            (audit_id,),
        ).fetchone()
        payload_row = superuser.execute(
            "SELECT before_after_json, app.payload_sha256(before_after_json) AS calc_sha "
            "FROM app.audit_log_payloads WHERE audit_log_id = %s",
            (audit_id,),
        ).fetchone()
        assert main_row["reason"] == "核对条款修订"
        assert len(main_row["payload_sha256"]) == 64
        assert main_row["payload_sha256"] == payload_row["calc_sha"]
        assert main_row["operator_id"] == ua_biz

        sys_row = superuser.execute(
            "SELECT operator_id, payload_sha256 FROM app.audit_logs WHERE id = %s",
            (sys_audit_id,),
        ).fetchone()
        assert sys_row["operator_id"] is None
        assert len(sys_row["payload_sha256"]) == 64

        # 演练项目必须被数据库触发器拒绝写操作记录
        with pytest.raises(psycopg.errors.RaiseException, match="演练项目不写操作记录"):
            with web_db.tenant_tx(ta) as conn:
                audit.write(conn, identity, drill_id, "checkpoint", uuid.uuid4(), "edit", payload={"x": 1})

        # app_web 不能修改或删除主表与副表
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with web_db.tenant_tx(ta) as conn:
                conn.execute("UPDATE app.audit_logs SET reason = 'tamper' WHERE id = %s", (audit_id,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with web_db.tenant_tx(ta) as conn:
                conn.execute("DELETE FROM app.audit_log_payloads WHERE audit_log_id = %s", (audit_id,))
    finally:
        worker_db.close()
        web_db.close()


def test_list_project_audit_logs_api_authz_pagination_and_purge_masking(
    client: TestClient, dev_settings: Settings, superuser, data
):
    """操作记录查询接口：成员可见、非成员404、分页排序、结标清理遮蔽副表但保留主记录与指纹。"""
    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F5List-{uuid.uuid4().hex[:6]}"}).json()
    pid = proj["id"]

    # 第 1 条审计：上传 PDF（document/upload，无副表）
    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    w = PdfWriter()
    w.add_blank_page(595, 842)
    buf = io.BytesIO()
    w.write(buf)
    assert (
        client.put(
            f"/api/batches/{bb['id']}/documents",
            content=buf.getvalue(),
            headers={"X-File-Name": quote("报价文件.pdf")},
        ).status_code
        == 201
    )

    # 第 2 条审计：带副表详情的编辑记录
    ta = UUID(data["ids"]["ta"])
    ua_biz = UUID(data["ids"]["ua_biz"])
    identity = Identity(tenant_id=ta, tenant_name="测试甲", user_id=ua_biz, display_name="甲商务")
    web_db = Database(dev_settings.web_conninfo(), 1, 2, name="f5-list-web")
    web_db.open()
    try:
        with web_db.tenant_tx(ta) as conn:
            second_id = audit.write(
                conn,
                identity,
                UUID(pid),
                "checkpoint",
                uuid.uuid4(),
                "edit",
                reason="手工修正限价",
                payload={"before": 100, "after": 90},
            )
    finally:
        web_db.close()

    # 成员查询全量 + 分页 + 参数校验
    resp = client.get(f"/api/projects/{pid}/audit-logs")
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 2
    assert rows[0]["id"] == str(second_id)
    assert rows[0]["operator_name"] == "甲商务"
    assert rows[0]["reason"] == "手工修正限价"
    assert rows[0]["payload"] == {"before": 100, "after": 90}
    assert len(rows[0]["payload_sha256"]) == 64
    assert rows[1]["action"] == "upload"
    assert rows[1]["payload"] is None
    assert rows[1]["payload_sha256"] is None

    p1 = client.get(f"/api/projects/{pid}/audit-logs?limit=1&offset=0").json()
    p2 = client.get(f"/api/projects/{pid}/audit-logs?limit=1&offset=1").json()
    assert len(p1) == 1 and len(p2) == 1 and p1[0]["id"] != p2[0]["id"]
    assert client.get(f"/api/projects/{pid}/audit-logs?limit=0").status_code == 422
    assert client.get(f"/api/projects/{pid}/audit-logs?limit=501").status_code == 422

    # 同企业非成员与跨企业用户均返回 404
    login(client, "a_tech")
    assert client.get(f"/api/projects/{pid}/audit-logs").status_code == 404
    login(client, "b_admin")
    assert client.get(f"/api/projects/{pid}/audit-logs").status_code == 404

    # 标记结标清理后（哪怕异步 Worker 还没删完副表）：副表立即遮蔽为 None，主表与指纹仍在
    superuser.execute("UPDATE app.projects SET purged_at = now() WHERE tenant_id = %s AND id = %s", (ta, pid))
    login(client, "a_biz")
    after_flag = client.get(f"/api/projects/{pid}/audit-logs").json()
    assert len(after_flag) == 2
    assert after_flag[0]["id"] == str(second_id)
    assert after_flag[0]["payload"] is None
    assert after_flag[0]["payload_sha256"] == rows[0]["payload_sha256"]

    # Worker 物理删除副表后，主记录和指纹照常可查
    worker_db = Database(dev_settings.worker_conninfo(), 1, 2, name="f5-purge-worker")
    worker_db.open()
    try:
        with worker_db.tenant_tx(ta) as conn:
            conn.execute("DELETE FROM app.audit_log_payloads WHERE tenant_id = %s AND project_id = %s", (ta, pid))
    finally:
        worker_db.close()

    after_delete = client.get(f"/api/projects/{pid}/audit-logs").json()
    assert len(after_delete) == 2
    assert after_delete[0]["payload"] is None
    assert after_delete[0]["payload_sha256"] == rows[0]["payload_sha256"]

    login(client, "a_tech")
    assert client.get(f"/api/projects/{pid}/audit-logs").status_code == 404
