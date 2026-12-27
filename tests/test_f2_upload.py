"""F2 新建项目 + 批量上传：角色、批次状态、准入检查、重复规则、并发、删除、临时链接、操作记录。"""

import hashlib
import io
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import Mock
from urllib.parse import quote

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from pypdf import PdfWriter

from bid_precheck import pdfcheck
from bid_precheck.app import create_app
from bid_precheck.authz import load_batch
from bid_precheck.identity import load_identity
from bid_precheck.routes import documents

from .conftest import login


# ---------- 造测试 PDF ----------

def make_pdf(pages: int = 2, user_password: str | None = None, owner_password: str | None = None) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(595, 842)
    w.add_metadata({"/Title": uuid.uuid4().hex})   # 每份内容都不一样
    if owner_password is not None:
        w.encrypt(user_password=user_password or "", owner_password=owner_password, algorithm="RC4-128")
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def put(client, batch_id, data, name="商务标.pdf"):
    return client.put(f"/api/batches/{batch_id}/documents", content=data, headers={"X-File-Name": quote(name)})


def new_project(client, name=None, **kw):
    r = client.post("/api/projects", json={"name": name or f"测试项目-{uuid.uuid4().hex[:6]}", **kw})
    assert r.status_code == 201, r.text
    return r.json()


def new_batch(client, project_id, batch_type="bid", **kw):
    r = client.post(f"/api/projects/{project_id}/batches", json={"batch_type": batch_type, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def audit_actions(superuser, target_id):
    return [r["action"] for r in superuser.execute(
        "SELECT action FROM app.audit_logs WHERE target_id = %s ORDER BY created_at", (target_id,)).fetchall()]


# ---------- 新建项目与角色 ----------

def test_新建项目后建的人是负责人(client, superuser):
    login(client, "a_tech")
    p = new_project(client)
    assert p["my_role"] == "admin"
    row = superuser.execute("SELECT role FROM app.project_members WHERE project_id = %s", (p["id"],)).fetchall()
    assert [r["role"] for r in row] == ["admin"]
    assert p["id"] in [x["id"] for x in client.get("/api/projects").json()]


def test_项目名为空422(client):
    login(client, "a_tech")
    assert client.post("/api/projects", json={"name": "   "}).status_code == 422


def test_截标时间缺时区422(client):
    login(client, "a_tech")
    r = client.post("/api/projects", json={"name": "测试项目", "bid_deadline": "2027-01-15T09:30:00"})
    assert r.status_code == 422
    assert "时区" in r.json()["detail"]


def test_截标时间按指定时区准确入库(client, superuser):
    login(client, "a_tech")
    p = new_project(client, bid_deadline="2027-01-15T09:30:00+08:00")
    expected = datetime(2027, 1, 15, 1, 30, tzinfo=UTC)
    assert datetime.fromisoformat(p["bid_deadline"]) == expected
    row = superuser.execute("SELECT bid_deadline FROM app.projects WHERE id = %s", (p["id"],)).fetchone()
    assert row["bid_deadline"] == expected


def test_技术和商务都能上传(client, data):
    pa1 = data["ids"]["pa1"]   # a_tech 是技术、a_biz 是商务
    for who in ("a_tech", "a_biz"):
        login(client, who)
        b = new_batch(client, pa1)
        assert put(client, b["id"], make_pdf()).status_code == 201


# ---------- 批次 ----------

def test_招标文件批次只能有一批没放弃的(client):
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"], "tender_init")
    assert client.post(f'/api/projects/{p["id"]}/batches', json={"batch_type": "tender_init"}).status_code == 409
    assert client.post(f'/api/batches/{b["id"]}/abort').status_code == 200
    new_batch(client, p["id"], "tender_init")   # 放弃后可以重建


def test_招标变更要填序号和日期且序号不能重复(client):
    login(client, "a_biz")
    p = new_project(client)
    assert client.post(f'/api/projects/{p["id"]}/batches', json={"batch_type": "addendum"}).status_code == 422
    new_batch(client, p["id"], "addendum", addendum_seq=1, official_issued_date="2027-01-05")
    r = client.post(f'/api/projects/{p["id"]}/batches',
                    json={"batch_type": "addendum", "addendum_seq": 1, "official_issued_date": "2027-01-06"})
    assert r.status_code == 409


def test_招标变更序号允许整数上限_超出返回422(client):
    login(client, "a_biz")
    p = new_project(client)
    new_batch(client, p["id"], "addendum", addendum_seq=2_147_483_647, official_issued_date="2027-01-05")
    r = client.post(f'/api/projects/{p["id"]}/batches',
                    json={"batch_type": "addendum", "addendum_seq": 9999999999, "official_issued_date": "2027-01-06"})
    assert r.status_code == 422
    assert "变更序号" in r.json()["detail"]


def test_演练项目只禁止招标文件和招标变更_放开投标文件且不写操作记录(client, superuser):
    login(client, "a_biz")
    p = new_project(client, is_drill=True)
    # 禁止招标文件和招标变更批次
    assert client.post(f'/api/projects/{p["id"]}/batches', json={"batch_type": "tender_init"}).status_code == 409
    assert client.post(
        f'/api/projects/{p["id"]}/batches',
        json={"batch_type": "addendum", "addendum_seq": 1, "official_issued_date": "2027-01-05"},
    ).status_code == 409

    # 放开投标文件批次的新建、上传、删除、放弃
    b1 = new_batch(client, p["id"], "bid")
    up1 = put(client, b1["id"], make_pdf(2), "演练投标1.pdf")
    assert up1.status_code == 201, up1.text
    assert superuser.execute("SELECT count(*) AS n FROM app.audit_logs WHERE project_id = %s", (p["id"],)).fetchone()["n"] == 0
    assert client.delete(f'/api/documents/{up1.json()["id"]}').status_code == 200
    assert superuser.execute("SELECT count(*) AS n FROM app.audit_logs WHERE project_id = %s", (p["id"],)).fetchone()["n"] == 0
    assert client.post(f'/api/batches/{b1["id"]}/abort').status_code == 200

    # 重建投标文件批次并上传、封存，全程无操作记录
    b2 = new_batch(client, p["id"], "bid")
    up2 = put(client, b2["id"], make_pdf(1), "演练投标2.pdf")
    assert up2.status_code == 201, up2.text
    assert client.post(f'/api/batches/{b2["id"]}/seal').status_code == 200
    assert superuser.execute("SELECT count(*) AS n FROM app.audit_logs WHERE project_id = %s", (p["id"],)).fetchone()["n"] == 0


def test_上传落库时复核演练标记(client, superuser, monkeypatch):
    # 数据库禁止修改 is_drill，只在拿锁后的查询结果里模拟演练项目；tender_init 批次必须被拒。
    login(client, "a_biz")
    p = new_project(client)
    tender_batch = new_batch(client, p["id"], "tender_init")

    def load_as_drill(conn, identity, batch_id, *, lock=False):
        row = load_batch(conn, identity, batch_id, lock=lock)
        if lock:
            row["is_drill"] = True
        return row

    monkeypatch.setattr(documents, "load_batch", load_as_drill)
    r = put(client, tender_batch["id"], make_pdf())
    assert r.status_code == 409 and "演练项目" in r.json()["detail"]
    assert superuser.execute("SELECT 1 FROM app.documents WHERE batch_id = %s", (tender_batch["id"],)).fetchone() is None


def test_空批次不能封存_封存后不能再传也不能删(client):
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"])
    assert client.post(f'/api/batches/{b["id"]}/seal').status_code == 409
    doc = put(client, b["id"], make_pdf()).json()
    assert client.post(f'/api/batches/{b["id"]}/seal').status_code == 200
    assert put(client, b["id"], make_pdf(), "另一份.pdf").status_code == 409
    assert client.delete(f'/api/documents/{doc["id"]}').status_code == 409
    assert client.post(f'/api/batches/{b["id"]}/seal').status_code == 409   # 不能重复封存


# ---------- 上传成功 ----------

def test_上传成功_页数指纹对象位置和操作记录都对(client, superuser, data):
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"])
    pdf = make_pdf(3)
    r = put(client, b["id"], pdf, "技术标（第一册）.pdf")
    assert r.status_code == 201, r.text
    doc = r.json()
    assert doc["page_count"] == 3
    assert doc["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert doc["file_name"] == "技术标（第一册）.pdf"

    path = superuser.execute("SELECT storage_path FROM app.documents WHERE id = %s", (doc["id"],)).fetchone()["storage_path"]
    assert path == f'tenants/{data["ids"]["ta"]}/projects/{p["id"]}/batches/{b["id"]}/{doc["id"]}.pdf'
    assert audit_actions(superuser, doc["id"]) == ["upload"]

    listed = client.get(f'/api/projects/{p["id"]}/batches').json()
    assert [d["id"] for d in listed[0]["documents"]] == [doc["id"]]


def test_临时链接能下载原文件_不带签名被拒(client):
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"])
    pdf = make_pdf()
    doc = put(client, b["id"], pdf).json()
    url = client.get(f'/api/documents/{doc["id"]}/url').json()["url"]
    status, body = http_get(url)
    assert status == 200 and body == pdf
    assert http_get(url.split("?", 1)[0])[0] in (401, 403)


# ---------- 权限 ----------

def test_非成员和别家企业都碰不到批次和文件(client, data):
    login(client, "a_biz")
    p = new_project(client)                 # a_biz 建的，a_tech 不是成员
    b = new_batch(client, p["id"])
    doc = put(client, b["id"], make_pdf()).json()
    for who in ("a_tech", "b_admin"):
        login(client, who)
        assert put(client, b["id"], make_pdf(), "x.pdf").status_code == 404
        assert client.get(f'/api/projects/{p["id"]}/batches').status_code == 404
        assert client.get(f'/api/documents/{doc["id"]}/url').status_code == 404
        assert client.delete(f'/api/documents/{doc["id"]}').status_code == 404
        assert client.post(f'/api/batches/{b["id"]}/seal').status_code == 404


def test_同企业非成员不等批次行锁直接404(client, batch, data, superuser):
    ids = data["ids"]
    db = client.app.state.db
    identity = load_identity(db, uuid.UUID(ids["ta"]), uuid.UUID(ids["ua_tech"]))
    with superuser.transaction():
        superuser.execute("SELECT 1 FROM app.document_batches WHERE id = %s FOR UPDATE", (batch["id"],))
        with db.tenant_tx(identity.tenant_id) as conn:
            conn.execute("SET LOCAL lock_timeout = '500ms'")
            with pytest.raises(HTTPException) as error:
                load_batch(conn, identity, uuid.UUID(batch["id"]), lock=True)
            assert error.value.status_code == 404


# ---------- 准入检查 ----------

@pytest.fixture
def batch(client):
    login(client, "a_biz")
    p = new_project(client)
    return new_batch(client, p["id"])


def test_并发检查PDF要等上一份关闭后再打开(monkeypatch, tmp_path):
    # 用替身让两个线程争用同一段代码，回归时也不会并发进入真实 PDFium。
    closing = threading.Event()
    second_ready = threading.Event()
    second_opened = threading.Event()

    class Document:
        def __init__(self, path):
            self.first = path.endswith("first.pdf")
            if not self.first:
                second_opened.set()

        def __len__(self):
            return 2

        def close(self):
            if self.first:
                closing.set()
                assert second_ready.wait(timeout=5)
                assert not second_opened.wait(timeout=0.3), "上一份 PDF 尚未关闭就打开了下一份"

    def inspect_second():
        second_ready.set()
        return pdfcheck.inspect_pdf(tmp_path / "second.pdf")

    monkeypatch.setattr(pdfcheck.pdfium, "PdfDocument", Document)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(pdfcheck.inspect_pdf, tmp_path / "first.pdf")
        assert closing.wait(timeout=5)
        second = pool.submit(inspect_second)
        assert first.result(timeout=5) == second.result(timeout=5) == 2
        assert second_opened.is_set()


def test_不是PDF拒收(client, batch):
    r = put(client, batch["id"], b"this is not a pdf")
    assert r.status_code == 422 and "不是有效的 PDF" in r.json()["detail"]


def test_空文件拒收(client, batch):
    assert put(client, batch["id"], b"").status_code == 422


def test_文件名不是pdf拒收(client, batch):
    assert put(client, batch["id"], make_pdf(), "商务标.docx").status_code == 422


@pytest.mark.parametrize("name", [".pdf", "..pdf", " .pdf", ". .PDF", "a\x7fb.pdf", "\tx.pdf", "x.pdf\n", "a\x85b.pdf"])
def test_主名为空或只有点或含控制字符拒收(client, batch, name):
    assert put(client, batch["id"], make_pdf(), name).status_code == 422


def test_有打开密码拒收(client, batch):
    r = put(client, batch["id"], make_pdf(user_password="u1", owner_password="o1"))
    assert r.status_code == 422 and "打开密码" in r.json()["detail"]


def test_只有权限密码照常接收(client, batch):
    r = put(client, batch["id"], make_pdf(2, owner_password="o1"))
    assert r.status_code == 201 and r.json()["page_count"] == 2


@pytest.fixture
def small_limit_client(dev_settings):
    s = dev_settings.model_copy(update={"upload_max_bytes": 2000})
    with TestClient(create_app(s)) as c:
        yield c


def test_超过上限拒收_声明大小时直接拒(small_limit_client):
    c = small_limit_client
    login(c, "a_biz")
    b = new_batch(c, new_project(c)["id"])
    big = make_pdf(30)
    assert len(big) > 2000
    r = put(c, b["id"], big)
    assert r.status_code == 413
    assert r.json()["detail"] == "文件超过 2000 字节，请联系我们"


def test_超过上限拒收_不声明大小时边收边卡(small_limit_client, superuser):
    c = small_limit_client
    login(c, "a_biz")
    b = new_batch(c, new_project(c)["id"])
    big = make_pdf(30)

    def chunks():   # 生成器上传：不带 Content-Length，只能边收边数
        for i in range(0, len(big), 500):
            yield big[i:i + 500]

    r = c.put(f'/api/batches/{b["id"]}/documents', content=chunks(), headers={"X-File-Name": quote("大文件.pdf")})
    assert r.status_code == 413
    assert r.json()["detail"] == "文件超过 2000 字节，请联系我们"
    assert superuser.execute("SELECT count(*) AS n FROM app.documents WHERE batch_id = %s", (b["id"],)).fetchone()["n"] == 0


def test_默认上限提示500MB(client, batch):
    r = client.put(f'/api/batches/{batch["id"]}/documents', content=b"",
                   headers={"X-File-Name": "test.pdf", "Content-Length": str(500 * 1024 * 1024 + 1)})
    assert r.status_code == 413
    assert r.json()["detail"] == "文件超过 500 MB，请联系我们"


# ---------- 重复规则 ----------

def test_同一批次内容相同拒收_提示已传的文件名(client, batch):
    pdf = make_pdf()
    assert put(client, batch["id"], pdf, "商务标.pdf").status_code == 201
    r = put(client, batch["id"], pdf, "商务标(1).pdf")
    assert r.status_code == 409 and "商务标.pdf" in r.json()["detail"]


def test_同一批次同名不同内容拒收(client, batch):
    assert put(client, batch["id"], make_pdf(), "商务标.pdf").status_code == 201
    r = put(client, batch["id"], make_pdf(), "商务标.pdf")
    assert r.status_code == 409 and "改名" in r.json()["detail"]


def test_不同批次传同一份照常接收(client):
    login(client, "a_biz")
    p = new_project(client)
    pdf = make_pdf()
    b1, b2 = new_batch(client, p["id"]), new_batch(client, p["id"])
    assert put(client, b1["id"], pdf).status_code == 201
    assert put(client, b2["id"], pdf).status_code == 201


def test_两个请求同时传同一份文件只进去一份(client, dev_settings, data, superuser):
    """模拟另一个上传请求正处在「锁住批次、写入、还没提交」那一刻：本次上传必须等它提交，然后被判重复。"""
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"])
    pdf = make_pdf()
    sha = hashlib.sha256(pdf).hexdigest()
    ta = data["ids"]["ta"]

    other = psycopg.connect(dev_settings.web_conninfo(), row_factory=dict_row)
    other.execute("SELECT set_config('app.tenant_id', %s, true)", (ta,))
    other.execute("SELECT 1 FROM app.document_batches WHERE tenant_id = %s AND id = %s FOR UPDATE", (ta, b["id"]))
    other_doc = uuid.uuid4()
    other.execute(
        "INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) "
        "VALUES (%s, %s, %s, %s, '先到的.pdf', %s, %s, 2)",
        (other_doc, ta, p["id"], b["id"], f'tenants/{ta}/projects/{p["id"]}/batches/{b["id"]}/{other_doc}.pdf', sha),
    )

    result = {}
    t = threading.Thread(target=lambda: result.setdefault("r", put(client, b["id"], pdf, "后到的.pdf")))
    t.start()
    t.join(timeout=3)
    assert t.is_alive(), "上传没有等另一个请求提交就返回了：说明写入前没有锁住批次"
    other.commit()
    other.close()
    t.join(timeout=10)
    r = result["r"]
    assert r.status_code == 409 and "先到的.pdf" in r.json()["detail"]
    rows = superuser.execute("SELECT file_name FROM app.documents WHERE batch_id = %s", (b["id"],)).fetchall()
    assert [x["file_name"] for x in rows] == ["先到的.pdf"]
    # 被拒的那份已传进对象存储的对象要删掉
    s3 = client.app.state.storage
    keys = [o["Key"] for o in s3.client.list_objects_v2(
        Bucket=s3.bucket, Prefix=f'tenants/{ta}/projects/{p["id"]}/batches/{b["id"]}/').get("Contents", [])]
    assert keys == []


# ---------- 删除 ----------

def test_上传中可以删文件_对象一起删且留操作记录(client, superuser):
    login(client, "a_biz")
    p = new_project(client)
    b = new_batch(client, p["id"])
    doc = put(client, b["id"], make_pdf()).json()
    url = client.get(f'/api/documents/{doc["id"]}/url').json()["url"]
    assert client.delete(f'/api/documents/{doc["id"]}').status_code == 200
    assert client.get(f'/api/documents/{doc["id"]}/url').status_code == 404
    assert http_get(url)[0] == 404
    assert audit_actions(superuser, doc["id"]) == ["upload", "delete"]
    # 删掉后同名文件可以重新传
    assert put(client, b["id"], make_pdf()).status_code == 201


def test_并发删除同一文件只删一次且只写一条删除记录(client, batch, superuser, monkeypatch):
    doc = put(client, batch["id"], make_pdf()).json()
    storage = client.app.state.storage
    delete = Mock(wraps=storage.delete)
    monkeypatch.setattr(storage, "delete", delete)

    # 两个请求都读到同一文件后再去抢批次锁，排除第二个请求一开始就查不到文件的情况。
    loaded = threading.Barrier(2, timeout=5)
    load = documents._load_document

    def load_together(*args, **kwargs):
        row = load(*args, **kwargs)
        loaded.wait()
        return row

    monkeypatch.setattr(documents, "_load_document", load_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(client.delete, f'/api/documents/{doc["id"]}') for _ in range(2)]
        responses = sorted((f.result(timeout=10) for f in requests), key=lambda r: r.status_code)
    assert [r.status_code for r in responses] == [200, 404]
    assert responses[1].json()["detail"] == "文件不存在或你不是该项目成员"
    assert audit_actions(superuser, doc["id"]) == ["upload", "delete"]
    delete.assert_called_once()


# ---------- 结标清理 ----------

def test_结标清理后不能建批次上传封存放弃删除或取链接(client, batch, superuser, monkeypatch):
    doc = put(client, batch["id"], make_pdf()).json()
    storage = client.app.state.storage
    sign = Mock(wraps=storage.presign_get)
    monkeypatch.setattr(storage, "presign_get", sign)
    superuser.execute("UPDATE app.projects SET purged_at = now() WHERE id = %s", (batch["project_id"],))

    for r in (
        client.post(f'/api/projects/{batch["project_id"]}/batches', json={"batch_type": "bid"}),
        put(client, batch["id"], make_pdf(), "new.pdf"),
        client.post(f'/api/batches/{batch["id"]}/seal'),
        client.post(f'/api/batches/{batch["id"]}/abort'),
        client.delete(f'/api/documents/{doc["id"]}'),
    ):
        assert r.status_code == 409 and "结标清理" in r.json()["detail"], r.request.url.path
    link = client.get(f'/api/documents/{doc["id"]}/url')
    assert link.status_code == 410 and link.json()["detail"] == "项目已标记结标清理，原文件不可访问"
    sign.assert_not_called()
    assert audit_actions(superuser, doc["id"]) == ["upload"]
    assert superuser.execute("SELECT status FROM app.document_batches WHERE id = %s",
                             (batch["id"],)).fetchone()["status"] == "uploading"
    login(client, "a_tech")
    assert client.get(f'/api/documents/{doc["id"]}/url').status_code == 404


def test_上传途中结标清理_退回已存对象且不写文件和操作记录(client, batch, superuser, monkeypatch):
    storage = client.app.state.storage
    put_file = storage.put_file
    uploaded = []

    def put_then_purge(key, path):
        put_file(key, path)
        assert storage.client.head_object(Bucket=storage.bucket, Key=key)["ContentLength"] > 0
        uploaded.append(key)
        superuser.execute("UPDATE app.projects SET purged_at = now() WHERE id = %s", (batch["project_id"],))

    monkeypatch.setattr(storage, "put_file", put_then_purge)
    r = put(client, batch["id"], make_pdf())
    assert r.status_code == 409 and "结标清理" in r.json()["detail"]
    (key,) = uploaded
    assert not storage.client.list_objects_v2(Bucket=storage.bucket, Prefix=key).get("Contents")
    assert superuser.execute("SELECT 1 FROM app.documents WHERE batch_id = %s", (batch["id"],)).fetchone() is None
    assert superuser.execute("SELECT 1 FROM app.audit_logs WHERE project_id = %s", (batch["project_id"],)).fetchone() is None


@pytest.mark.parametrize("operation", ["create", "abort"])
def test_批次操作等结标清理提交后复核项目状态(client, batch, superuser, operation):
    project_id = batch["project_id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with superuser.transaction():
            superuser.execute("UPDATE app.projects SET purged_at = now() WHERE id = %s", (project_id,))
            if operation == "create":
                future = pool.submit(client.post, f"/api/projects/{project_id}/batches", json={"batch_type": "bid"})
            else:
                future = pool.submit(client.post, f'/api/batches/{batch["id"]}/abort')
            # 确认请求已在等这笔事务，避免清理先提交、测试实际只走了普通的已清理分支。
            deadline = time.monotonic() + 5
            while not superuser.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            ).fetchone():
                assert not future.done() and time.monotonic() < deadline, "批次操作没有等项目锁"
                time.sleep(0.01)
        r = future.result(timeout=5)
    assert r.status_code == 409 and "结标清理" in r.json()["detail"]
    rows = superuser.execute("SELECT id, status FROM app.document_batches WHERE project_id = %s", (project_id,)).fetchall()
    assert [(str(row["id"]), row["status"]) for row in rows] == [(batch["id"], "uploading")]
