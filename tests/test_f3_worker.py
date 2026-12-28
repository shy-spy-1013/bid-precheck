"""F3 后台任务通道：发起检查、两阶段建单、并发领活、租约心跳、超时回收、脑裂防护、Fast Fail、协作取消与 Span 追踪。"""

import hashlib
import io
import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from urllib.parse import quote

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from pypdf import PdfWriter

from bid_precheck.app import create_app
from bid_precheck.config import Settings
from bid_precheck.db import Database
from bid_precheck.worker import (
    CHECK_FAILED_REASON,
    FindingDraft,
    JobContext,
    JobHandlers,
    JobPermanentError,
    PageFastFail,
    ParsedPageResult,
    QuoteItemDraft,
    ReviewWorker,
    fake_check_checkpoint,
    fake_parse_page,
    main as worker_main,
    run_worker_pool,
)

from .conftest import login


# ---------- 辅助函数 ----------

def _make_pdf(pages: int = 2) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(595, 842)
    w.add_metadata({"/Title": uuid.uuid4().hex})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _new_project(client: TestClient, *, is_drill: bool = False) -> dict:
    r = client.post("/api/projects", json={"name": f"F3项目-{uuid.uuid4().hex[:6]}", "is_drill": is_drill})
    assert r.status_code == 201, r.text
    return r.json()


def _create_sealed_batch(client: TestClient, project_id: str, batch_type: str, pages_list: list[int]) -> dict:
    r = client.post(f"/api/projects/{project_id}/batches", json={"batch_type": batch_type})
    assert r.status_code == 201, r.text
    batch = r.json()
    for idx, pages in enumerate(pages_list, start=1):
        name = f"文件{idx}.pdf"
        up = client.put(
            f"/api/batches/{batch['id']}/documents",
            content=_make_pdf(pages),
            headers={"X-File-Name": quote(name)},
        )
        assert up.status_code == 201, up.text
    seal = client.post(f"/api/batches/{batch['id']}/seal")
    assert seal.status_code == 200, seal.text
    return batch


def _seed_checkpoint_set(
    superuser,
    tenant_id: str,
    project_id: str,
    source_batch_id: str | None,
    user_id: str,
    *,
    locked: bool = True,
    with_ceiling: bool = False,
    quote_requirement: str = "not_applicable",  # F3 调度夹具默认不含报价
    checkpoints_spec: list[tuple[str, str, str]] | None = None,
) -> dict:
    """用超级用户写入要点表与要点（阶段 1 拆解尚未实现，F3 测试直接准备前置数据）。"""
    cp_set_id = str(uuid.uuid4())
    superuser.execute(
        "INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id, quote_requirement) "
        "VALUES (%s, %s, %s, %s, %s)",
        (cp_set_id, tenant_id, project_id, source_batch_id, "required" if with_ceiling else quote_requirement),
    )
    is_drill = source_batch_id is None
    spec = checkpoints_spec if checkpoints_spec is not None else [
        ("CP-001", "red", "投标总价不得超过最高限价 385 万元" if with_ceiling else "须提供有效营业执照"),
        ("CP-002", "yellow", "具备等保三级测评资质"),
    ]
    cp_ids: list[str] = []
    for code, severity, summary in spec:
        cp_id = str(uuid.uuid4())
        cp_ids.append(cp_id)
        refs = "[]" if is_drill else json.dumps([{"page": 1}])
        superuser.execute(
            """
            INSERT INTO app.checkpoints
                   (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity,
                    summary, content_hash, is_drill, source_refs_json, status)
            VALUES (%s, %s, %s, %s, %s, %s, '综合', %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                cp_id,
                tenant_id,
                project_id,
                cp_set_id,
                str(uuid.uuid4()),
                code,
                severity,
                summary,
                hashlib.sha256(f"{code}:{summary}".encode()).hexdigest(),
                is_drill,
                refs,
                "locked" if locked else "pending",
            ),
        )
    if with_ceiling:
        superuser.execute(
            """
            INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, budget_amount, max_ceiling_price)
            VALUES (%s, %s, 3900000, 3850000)
            """,
            (tenant_id, cp_set_id),
        )
    if locked:
        superuser.execute(
            "UPDATE app.checkpoint_sets SET status = 'locked', locked_by = %s, locked_at = now() WHERE id = %s",
            (user_id, cp_set_id),
        )
    return {"id": cp_set_id, "checkpoint_ids": cp_ids}


def _drain(worker: ReviewWorker, *, max_steps: int = 100, until=None) -> int:
    steps = 0
    idle_deadline = None
    while steps < max_steps:
        if worker.run_once():
            steps += 1
            idle_deadline = None
            continue
        if until is None or until():
            break
        # 其他事务持锁时出队可能暂时为空。只在调用方明确需要终态时等待。
        if idle_deadline is None:
            idle_deadline = time.monotonic() + 5
        assert time.monotonic() < idle_deadline, "队列持续空闲，目标状态仍未到达"
        time.sleep(.01)
    assert steps < max_steps, "Worker 循环步数超出预期，疑似未收敛"
    return steps


# ---------- 1. 配置与权限边界 ----------

def test_Web不配Worker密码也能启动_Worker缺密码拒绝连库(monkeypatch, isolated_services):
    monkeypatch.setenv("APP_WORKER_PASSWORD", "")
    s = Settings(app_env="prod", dev_identity_switch=False, app_worker_password=None)
    assert (s.db_name, s.s3_bucket) == isolated_services
    with TestClient(create_app(s)) as c:
        assert c.get("/api/health").status_code == 200
    with pytest.raises(RuntimeError, match="APP_WORKER_PASSWORD"):
        s.worker_conninfo()


def test_Worker未设租户直查任务表得0行_Web不能调出队和回收(dev_settings, worker_db):
    with worker_db.pool.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM app.review_jobs").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM app.review_runs").fetchone()["n"] == 0

    with psycopg.connect(dev_settings.web_conninfo(), row_factory=dict_row) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM app.dequeue_review_job('web', 60)")
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM app.reap_one_expired_review_job()")


# ---------- 2. 发起检查与边界护栏 ----------

def test_发起检查边界_未封存_不匹配mode_双击防重_结标清理_非成员404(client, data, dev_settings, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [2])
    cp_locked = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)

    # 非 bid 批次、未封存批次、模式不匹配
    assert client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": tender["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
    ).status_code == 409
    uploading_bid = client.post(f"/api/projects/{p['id']}/batches", json={"batch_type": "bid"}).json()
    assert client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": uploading_bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
    ).status_code == 409
    assert client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "drill"},
    ).status_code == 409
    assert client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "skip_stage1"},
    ).status_code == 409

    # 正常发起 + 双击防重 409
    r = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
    )
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["status"] == "queued"
    assert run["checkpoint_set_was_locked_at_submit"] is True

    dup = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
    )
    assert dup.status_code == 409

    # 同企业非成员（a_biz 不是此项目成员）和别家企业（b_admin）一律 404，且不等锁
    with psycopg.connect(dev_settings.web_conninfo(), row_factory=dict_row) as holder:
        with holder.transaction():
            holder.execute("SELECT set_config('app.tenant_id', %s, true)", (ids["ta"],))
            holder.execute("SELECT 1 FROM app.review_runs WHERE id = %s FOR UPDATE", (run["id"],))
            for caller in ("a_biz", "b_admin"):
                login(client, caller)
                assert client.post(
                    f"/api/projects/{p['id']}/review-runs",
                    json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
                ).status_code == 404
                assert client.get(f"/api/projects/{p['id']}/review-runs").status_code == 404
                assert client.get(f"/api/review-runs/{run['id']}").status_code == 404
                assert client.post(f"/api/review-runs/{run['id']}/cancel").status_code == 404

    # 跑完后可以再次发起；结标清理后不能再发起
    login(client, "a_tech")
    _drain(ReviewWorker(worker_db, handlers=JobHandlers()))
    assert client.get(f"/api/review-runs/{run['id']}").json()["status"] == "completed"

    superuser.execute("UPDATE app.projects SET purged_at = now() WHERE id = %s", (p["id"],))
    assert client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_locked["id"], "entry_mode": "formal"},
    ).status_code == 409


def test_先不锁定直接检查_自动冻结草稿要点表_且全链路跑通(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [2, 1])  # 共 3 页
    cp_draft = _seed_checkpoint_set(
        superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=False, with_ceiling=True
    )

    r = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_draft["id"], "entry_mode": "skip_stage1"},
    )
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["checkpoint_set_was_locked_at_submit"] is False
    assert superuser.execute("SELECT status FROM app.checkpoint_sets WHERE id = %s", (cp_draft["id"],)).fetchone()["status"] == "frozen_unlocked"

    # 初始进度：0/3 页，0/2 要点
    d0 = client.get(f"/api/review-runs/{run['id']}").json()
    assert d0["pages"] == {"total": 3, "done": 0, "ok": 0, "fast_fail": 0, "failed_pages": []}
    assert d0["checkpoints"] == {"total": 2, "done": 0, "succeeded": 0, "failed": 0, "cancelled": 0}
    assert d0["quotes"]["status"] == "not_queued"

    # 逐步跑完：1 prepare_run + 3 parse_page + 2 check_checkpoint + 1 check_quotes = 7 步
    steps = _drain(ReviewWorker(worker_db, handlers=JobHandlers()))
    assert steps == 7

    d1 = client.get(f"/api/review-runs/{run['id']}").json()
    assert d1["status"] == "completed"
    assert d1["started_at"] is not None and d1["finished_at"] is not None
    assert d1["pages"]["done"] == 3 and d1["pages"]["ok"] == 3
    assert d1["checkpoints"]["done"] == 2 and d1["checkpoints"]["succeeded"] == 2
    assert d1["quotes"]["status"] == "succeeded"
    # 有限价配置时，假报价核查诚实生成 1 条 check_failed（red 不算进 red 业务问题统计，归 check_failed）
    assert d1["findings_summary"] == {"red": 0, "yellow": 0, "need_human": 0, "check_failed": 1}

    # 同一已解析批次再发起一轮：prepare_run 直接跳过已完成的 3 页，进入阶段 2（1 prepare + 2 cp + 1 quotes = 4 步）
    r2 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_draft["id"], "entry_mode": "skip_stage1"},
    )
    assert r2.status_code == 201, r2.text
    assert _drain(ReviewWorker(worker_db, handlers=JobHandlers())) == 4
    assert client.get(f"/api/review-runs/{r2.json()['id']}").json()["status"] == "completed"


# ---------- 3. 多租户并发领活与隔离 ----------

def test_两家租户同时发起检查_多Worker并发抢活互不串账(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    pa = _new_project(client)
    ta_tender = _create_sealed_batch(client, pa["id"], "tender_init", [1])
    ta_bid = _create_sealed_batch(client, pa["id"], "bid", [3])
    ca = _seed_checkpoint_set(superuser, ids["ta"], pa["id"], ta_tender["id"], ids["ua_tech"], locked=True)
    run_a = client.post(
        f"/api/projects/{pa['id']}/review-runs",
        json={"bid_batch_id": ta_bid["id"], "checkpoint_set_id": ca["id"], "entry_mode": "formal"},
    ).json()

    login(client, "b_admin")
    pb = _new_project(client)
    tb_tender = _create_sealed_batch(client, pb["id"], "tender_init", [1])
    tb_bid = _create_sealed_batch(client, pb["id"], "bid", [3])
    cb = _seed_checkpoint_set(superuser, ids["tb"], pb["id"], tb_tender["id"], ids["ub_admin"], locked=True)
    run_b = client.post(
        f"/api/projects/{pb['id']}/review-runs",
        json={"bid_batch_id": tb_bid["id"], "checkpoint_set_id": cb["id"], "entry_mode": "formal"},
    ).json()

    stop = threading.Event()

    def _run_slot(slot_name: str) -> None:
        w = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id=slot_name, lease_seconds=30, heartbeat_seconds=10)
        while not stop.is_set():
            if not w.run_once():
                break

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_slot, "slot-1")
        f2 = pool.submit(_run_slot, "slot-2")
        f1.result(timeout=30)
        f2.result(timeout=30)

    assert client.get(f"/api/review-runs/{run_b['id']}").json()["status"] == "completed"
    login(client, "a_tech")
    assert client.get(f"/api/review-runs/{run_a['id']}").json()["status"] == "completed"
    # 确认两个 Worker 各自跨租户参与了干活（或至少全部任务正常落地、没有串租户）
    assert superuser.execute(
        "SELECT count(DISTINCT tenant_id) AS n FROM app.review_runs WHERE id IN (%s, %s)",
        (run_a["id"], run_b["id"]),
    ).fetchone()["n"] == 2


# ---------- 4. Fast Fail 与重试隔离 ----------

def test_单页坏页FastFail_红黄要点失败_报价失败_都不拖累整轮完成(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [2])
    cp_set = _seed_checkpoint_set(
        superuser,
        ids["ta"],
        p["id"],
        tender["id"],
        ids["ua_tech"],
        locked=True,
        with_ceiling=True,
        checkpoints_spec=[
            ("CP-001", "red", "红线要点"),
            ("CP-002", "yellow", "黄灯要点"),
            ("CP-003", "format", "普通要点（可重试后成功）"),
        ],
    )
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    attempts_cp3 = 0

    def parse_page_fn(ctx: JobContext) -> ParsedPageResult:
        if ctx.page["page_no"] == 1:
            raise PageFastFail("第 1 页扫描件严重倾斜无法识别", parse_route="vlm")
        return fake_parse_page(ctx)

    def check_cp_fn(ctx: JobContext):
        nonlocal attempts_cp3
        code = ctx.checkpoint["code"]
        if code == "CP-001":
            raise JobPermanentError("红线核查被网关拒绝")
        if code == "CP-002":
            raise RuntimeError("模型临时超时-sensitive-should-not-leak")
        if code == "CP-003":
            attempts_cp3 += 1
            if attempts_cp3 == 1:
                raise RuntimeError("短暂抖动")
        return fake_check_checkpoint(ctx)

    def check_quotes_fn(ctx: JobContext):
        raise JobPermanentError("报价提取服务不可用")

    worker = ReviewWorker(
        worker_db,
        handlers=JobHandlers(parse_page=parse_page_fn, check_checkpoint=check_cp_fn, check_quotes=check_quotes_fn),
    )
    _drain(worker)

    detail = client.get(f"/api/review-runs/{run['id']}").json()
    assert detail["status"] == "completed"
    assert detail["pages"]["ok"] == 1 and detail["pages"]["fast_fail"] == 1
    assert len(detail["pages"]["failed_pages"]) == 1
    assert detail["pages"]["failed_pages"][0]["page_no"] == 1
    assert "严重倾斜" in detail["pages"]["failed_pages"][0]["error_message"]
    assert detail["checkpoints"] == {"total": 3, "done": 3, "succeeded": 1, "failed": 2, "cancelled": 0}
    assert detail["quotes"]["status"] == "failed"

    findings = superuser.execute(
        """
        SELECT f.checkpoint_id, c.code, f.finding_type, f.level, f.diff_reason
          FROM app.review_findings f
          LEFT JOIN app.checkpoints c ON c.id = f.checkpoint_id
         WHERE f.run_id = %s
        """,
        (run["id"],),
    ).fetchall()
    by_key = {(r["code"] or "GLOBAL"): r for r in findings}
    assert by_key["CP-001"]["finding_type"] == "check_failed" and by_key["CP-001"]["level"] == "red"
    assert by_key["CP-002"]["finding_type"] == "check_failed" and by_key["CP-002"]["level"] == "need_human"
    assert by_key["GLOBAL"]["finding_type"] == "check_failed" and by_key["GLOBAL"]["level"] == "red"
    assert all(CHECK_FAILED_REASON in (r["diff_reason"] or "") for r in findings)
    # 异常内部信息不得进 error_message
    cp2_err = superuser.execute(
        "SELECT error_message FROM app.review_jobs WHERE run_id = %s AND target_id = %s",
        (run["id"], cp_set["checkpoint_ids"][1]),
    ).fetchone()["error_message"]
    assert "sensitive-should-not-leak" not in cp2_err and "RuntimeError" in cp2_err


# ---------- 5. 心跳续租、超时重领、最后一条超时耗尽原子回收 ----------

def test_心跳续租会刷新租约到期时间(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    assert run["id"]
    observed = {}

    def slow_parse(ctx: JobContext) -> ParsedPageResult:
        first = superuser.execute(
            "SELECT heartbeat_at, lease_expires_at FROM app.review_jobs WHERE id = %s", (ctx.job_id,)
        ).fetchone()
        deadline = time.monotonic() + 5
        while True:
            second = superuser.execute(
                "SELECT heartbeat_at, lease_expires_at FROM app.review_jobs WHERE id = %s", (ctx.job_id,)
            ).fetchone()
            if second["heartbeat_at"] > first["heartbeat_at"] or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        observed["hb_advanced"] = second["heartbeat_at"] > first["heartbeat_at"]
        observed["lease_extended"] = second["lease_expires_at"] > first["lease_expires_at"]
        return fake_parse_page(ctx)

    worker = ReviewWorker(
        worker_db,
        lease_seconds=10,
        heartbeat_seconds=0.4,
        handlers=JobHandlers(parse_page=slow_parse),
    )
    assert worker.run_once() is True  # prepare_run
    assert worker.run_once() is True  # slow parse_page
    assert observed == {"hb_advanced": True, "lease_extended": True}
    _drain(worker)


def test_Worker崩溃超时重领与最后一条任务耗尽重试原子收尾(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(
        superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "red", "红线要点")],
    )
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    assert run["id"]
    worker1 = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id="w-crash-1")
    worker2 = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id="w-recover-2")

    assert worker1.run_once() is True  # prepare_run
    assert worker1.run_once() is True  # parse_page
    # Phase 2 已建好 1 check_checkpoint + 1 check_quotes；手动模拟 w-crash-1 领走 check_quotes 并完成
    assert worker1.run_once() is True  # check_checkpoint
    assert worker1.run_once() is True  # check_quotes -> 现在 completed 吗？等等，让我们控好最后一条：

    # 再发起一轮：只演示最后一个任务先崩溃重领、再耗尽重试原子回收
    r2 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    assert worker1.run_once() is True  # prepare_run（跳过已解析页，直接建 1 cp + 1 quotes）
    assert worker1.run_once() is True  # check_checkpoint（完成第 1 条）

    # 现在只剩最后 1 条 check_quotes；模拟一个崩溃的 Worker 领了第 1 次后死掉，租约过期
    with worker_db.pool.connection() as conn:
        row = conn.execute("SELECT job_id FROM app.dequeue_review_job('dead-w1', 60)").fetchone()
        last_job_id = row["job_id"]
    superuser.execute("UPDATE app.review_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE id = %s", (last_job_id,))

    # w-recover-2 经 dequeue 重新领到（attempt_count 2 -> 3），如果它也半路崩溃：模拟租约再次过期且达到 max_attempts(3)
    with worker_db.pool.connection() as conn:
        row2 = conn.execute("SELECT job_id FROM app.dequeue_review_job('dead-w2', 60)").fetchone()
        assert row2["job_id"] == last_job_id
    superuser.execute(
        "UPDATE app.review_jobs SET attempt_count = max_attempts, lease_expires_at = now() - interval '5 seconds' WHERE id = %s",
        (last_job_id,),
    )

    # 关键验证（卡点 2）：Worker 调一次 run_once()，同一事务完成回收 + 写 red check_failed + 把检查收尾为 completed！
    assert worker2.run_once() is True
    detail = client.get(f"/api/review-runs/{r2['id']}").json()
    assert detail["status"] == "completed"
    assert detail["findings_summary"]["check_failed"] == 1
    assert superuser.execute("SELECT status FROM app.review_jobs WHERE id = %s", (last_job_id,)).fetchone()["status"] == "failed"


def test_prepare_run超时耗尽后检查收尾为failed(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    superuser.execute(
        """
        UPDATE app.review_jobs
           SET status = 'leased', worker_id = 'dead-init', attempt_count = max_attempts,
               lease_expires_at = now() - interval '10 seconds'
         WHERE run_id = %s AND job_type = 'prepare_run'
        """,
        (run["id"],),
    )
    assert ReviewWorker(worker_db, handlers=JobHandlers()).run_once() is True
    detail = client.get(f"/api/review-runs/{run['id']}").json()
    assert detail["status"] == "failed" and detail["finished_at"] is not None


# ---------- 6. 脑裂防护（Fencing） ----------

def test_脑裂防护_租约被别人接走后旧Worker写回被静默丢弃(client, data, superuser, worker_db, caplog):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    w1 = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id="w-stale")
    w2 = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id="w-fresh")
    assert w1.run_once() is True  # prepare_run

    in_handler = threading.Event()
    proceed = threading.Event()
    stale_digest = "0" * 64
    fresh_digest = "f" * 64

    def slow_stale_parse(ctx: JobContext) -> ParsedPageResult:
        in_handler.set()
        assert proceed.wait(timeout=10)
        return ParsedPageResult(parse_route="native", page_content_sha256=stale_digest)

    w1.handlers = JobHandlers(parse_page=slow_stale_parse)
    w2.handlers = JobHandlers(
        parse_page=lambda ctx: ParsedPageResult(parse_route="native", page_content_sha256=fresh_digest)
    )

    caplog.set_level(logging.INFO, logger="bid_precheck.trace")
    caplog.clear()
    t1 = threading.Thread(target=w1.run_once)
    t1.start()
    assert in_handler.wait(timeout=5)

    # w1 卡在执行期：租约过期 -> w2 接盘并完成该页
    superuser.execute(
        "UPDATE app.review_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE run_id = %s AND job_type = 'parse_page'",
        (run["id"],),
    )
    assert w2.run_once() is True
    assert superuser.execute(
        "SELECT page_content_sha256 FROM app.document_pages dp JOIN app.documents d ON d.id = dp.document_id "
        "WHERE d.batch_id = %s AND dp.page_no = 1",
        (bid["id"],),
    ).fetchone()["page_content_sha256"] == fresh_digest

    # 放行 w1：w1 写回前防脑裂检查发现租约已失，不得覆盖 w2 的 fresh_digest！
    proceed.set()
    t1.join(timeout=5)

    assert superuser.execute(
        "SELECT page_content_sha256 FROM app.document_pages dp JOIN app.documents d ON d.id = dp.document_id "
        "WHERE d.batch_id = %s AND dp.page_no = 1",
        (bid["id"],),
    ).fetchone()["page_content_sha256"] == fresh_digest
    spans = [json.loads(r.getMessage()) for r in caplog.records if r.name == "bid_precheck.trace"]
    assert any(s.get("attributes", {}).get("lease_lost") is True for s in spans)

    _drain(w2)
    assert client.get(f"/api/review-runs/{run['id']}").json()["status"] == "completed"


# ---------- 7. 协作取消与操作记录（F5） ----------

def test_排队中取消_及审计幂等_及已完成不可取消(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [2])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    # 连续调两次取消：均 200，只写 1 条 cancel 操作记录
    c1 = client.post(f"/api/review-runs/{run['id']}/cancel")
    c2 = client.post(f"/api/review-runs/{run['id']}/cancel")
    assert c1.status_code == 200 and c2.status_code == 200
    assert c1.json()["cancel_requested_at"] is not None

    audit_rows = superuser.execute(
        "SELECT action, target_type, operator_id FROM app.audit_logs WHERE target_id = %s",
        (run["id"],),
    ).fetchall()
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "cancel" and audit_rows[0]["target_type"] == "review_run"

    _drain(ReviewWorker(worker_db, handlers=JobHandlers()))
    detail = client.get(f"/api/review-runs/{run['id']}").json()
    assert detail["status"] == "cancelled"

    # 再发起一轮正常跑完后不能再取消
    run2 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    _drain(ReviewWorker(worker_db, handlers=JobHandlers()))
    assert client.post(f"/api/review-runs/{run2['id']}/cancel").status_code == 409


def test_进行中协作取消_心跳感知并提前停手(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [3])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    worker = ReviewWorker(worker_db, handlers=JobHandlers(), lease_seconds=12, heartbeat_seconds=0.3)
    assert worker.run_once() is True  # prepare_run 建成 3 个 parse_page

    started = threading.Event()
    saw_cancel_signal = False

    def cancellable_parse(ctx: JobContext) -> ParsedPageResult:
        nonlocal saw_cancel_signal
        started.set()
        for _ in range(50):
            if ctx.should_stop():
                saw_cancel_signal = True
                return fake_parse_page(ctx)
            time.sleep(0.1)
        raise AssertionError("心跳未在预期时间内感知到取消信号")

    worker.handlers = JobHandlers(parse_page=cancellable_parse)
    t = threading.Thread(target=worker.run_once)
    t.start()
    assert started.wait(timeout=5)

    assert client.post(f"/api/review-runs/{run['id']}/cancel").status_code == 200
    t.join(timeout=8)
    assert saw_cancel_signal is True

    _drain(worker)
    detail = client.get(f"/api/review-runs/{run['id']}").json()
    assert detail["status"] == "cancelled"
    assert detail["jobs_summary"]["pending"] == 0 and detail["jobs_summary"]["leased"] == 0
    assert detail["jobs_summary"]["cancelled"] == 3


def test_演练项目取消检查不写操作记录(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client, is_drill=True)
    batch = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], None, ids["ua_tech"], locked=False)

    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": batch["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "drill"},
    )
    assert run.status_code == 201, run.text
    run_id = run.json()["id"]
    assert client.post(f"/api/review-runs/{run_id}/cancel").status_code == 200
    assert superuser.execute("SELECT count(*) AS n FROM app.audit_logs WHERE project_id = %s", (p["id"],)).fetchone()["n"] == 0
    _drain(ReviewWorker(worker_db, handlers=JobHandlers()))
    assert client.get(f"/api/review-runs/{run_id}").json()["status"] == "cancelled"


def test_演练项目全流程_建批上传封存准备要点发起检查跑完且无操作记录(client, dev_settings, superuser):
    from bid_precheck.pdf_cache import PdfDiskCache
    from bid_precheck.pdf_parser import make_native_parse_handler
    from bid_precheck.storage import ObjectStorage
    from .test_f4_pdf_parser import _make_text_page

    login(client, "a_biz")
    p = _new_project(client, is_drill=True)
    pid = p["id"]

    # 1. 建投标文件批次并上传真实 1 页文字 PDF
    b_resp = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"})
    assert b_resp.status_code == 201, b_resp.text
    batch_id = b_resp.json()["id"]

    w = PdfWriter()
    _make_text_page(w, [(80, 600, "Drill Bid Response Page 1.", 12)])
    buf = io.BytesIO()
    w.write(buf)
    up = client.put(
        f"/api/batches/{batch_id}/documents",
        content=buf.getvalue(),
        headers={"X-File-Name": quote("演练投标文件.pdf")},
    )
    assert up.status_code == 201, up.text
    doc_id = up.json()["id"]

    # 2. 封存批次
    assert client.post(f"/api/batches/{batch_id}/seal").status_code == 200

    # 3. 准备演练要点表（开发期辅助接口）
    cp_resp = client.post(f"/api/dev/projects/{pid}/seed-checkpoint-set", json={"locked": False})
    assert cp_resp.status_code == 201, cp_resp.text
    cp_set_id = cp_resp.json()["id"]

    # 4. 发起演练检查
    run_resp = client.post(
        f"/api/projects/{pid}/review-runs",
        json={"bid_batch_id": batch_id, "checkpoint_set_id": cp_set_id, "entry_mode": "drill"},
    )
    assert run_resp.status_code == 201, run_resp.text
    run_id = run_resp.json()["id"]

    # 5. 挂载真 F4 解析器的 Worker 跑完
    worker_db = Database(dev_settings.worker_conninfo(), 1, 4, name="drill-e2e-worker")
    worker_db.open()
    storage = ObjectStorage(dev_settings)
    cache = PdfDiskCache(storage)
    try:
        worker = ReviewWorker(
            worker_db,
            worker_id="drill-e2e-w1",
            handlers=JobHandlers(parse_page=make_native_parse_handler(storage, cache, dev_settings)),
        )
        _drain(worker)
    finally:
        cache.close()
        worker_db.close()

    detail = client.get(f"/api/review-runs/{run_id}").json()
    assert detail["status"] == "completed"
    assert detail["pages"]["ok"] == 1
    assert detail["pages"]["fast_fail"] == 0
    page1 = client.get(f"/api/documents/{doc_id}/pages/1").json()
    assert page1["parse_status"] == "ok"
    assert "Drill Bid Response" in page1["extracted_text"]
    assert superuser.execute("SELECT count(*) AS n FROM app.audit_logs WHERE project_id = %s", (pid,)).fetchone()["n"] == 0


# ---------- 8. Span 追踪（F5） ----------

def test_Worker每个任务和超时回收都有Span追踪树且不泄敏感信息(client, data, superuser, worker_db, caplog):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    caplog.set_level(logging.INFO, logger="bid_precheck.trace")
    caplog.clear()

    worker = ReviewWorker(
        worker_db,
        worker_id="trace-w1",
        handlers=JobHandlers(check_checkpoint=lambda ctx: (_ for _ in ()).throw(RuntimeError("secret-boom-xyz"))),
    )
    _drain(worker)

    spans = [json.loads(r.getMessage()) for r in caplog.records if r.name == "bid_precheck.trace"]
    job_spans = [s for s in spans if s["name"] == "worker.job" and s["attributes"].get("run_id") == run["id"]]
    assert job_spans
    for js in job_spans:
        children = [s for s in spans if s["trace_id"] == js["trace_id"] and s["parent_span_id"] == js["span_id"]]
        assert children and all(c["name"] == "db.tenant_tx" for c in children)
    assert "secret-boom-xyz" not in caplog.text

    # 再测超时回收的 worker.reap_expired Span
    run2 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'dead', attempt_count = max_attempts, "
        "lease_expires_at = now() - interval '5 seconds' WHERE run_id = %s AND job_type = 'prepare_run'",
        (run2["id"],),
    )
    caplog.clear()
    assert worker.run_once() is True
    reap_spans = [json.loads(r.getMessage()) for r in caplog.records if r.name == "bid_precheck.trace"]
    assert any(s["name"] == "worker.reap_expired" and s["attributes"].get("tenant_id") == ids["ta"] for s in reap_spans)


# ---------- 9. 异常容错、写回被拒、回收防毒丸与非零退出（问题 2 回归） ----------

def test_写回外键被拒时不死Worker线程_立即重试并补写系统未完成核查(client, data, superuser, worker_db, caplog):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(
        superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "red", "红线要点"), ("CP-002", "yellow", "黄灯要点")],
    )
    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()

    bad_cp_id = uuid.uuid4()
    bad_attempts = 0
    bad_lock = threading.Lock()

    def bad_fk_check(ctx: JobContext) -> list[FindingDraft]:
        nonlocal bad_attempts
        if ctx.checkpoint["code"] == "CP-001":
            with bad_lock:
                bad_attempts += 1
            return [
                FindingDraft(
                    finding_type="compliance_gap",
                    level="red",
                    diff_reason="should-not-leak-row-detail-xyz",
                    checkpoint_id=bad_cp_id,
                )
            ]
        return []

    caplog.set_level(logging.ERROR)
    caplog.clear()
    handlers = JobHandlers(check_checkpoint=bad_fk_check)
    stop_event = threading.Event()
    workers = [
        ReviewWorker(worker_db, worker_id=f"fk-w-{i}", handlers=handlers)
        for i in range(2)
    ]
    threads = [
        threading.Thread(
            target=w.run_forever,
            args=(stop_event,),
            kwargs={"poll_interval": 0.05},
            name=f"fk-thread-{i}",
        )
        for i, w in enumerate(workers)
    ]
    for t in threads:
        t.start()
    try:
        deadline = time.monotonic() + 8.0
        detail = None
        while time.monotonic() < deadline:
            assert all(t.is_alive() for t in threads), "Worker 线程因写回外键拒收意外退出"
            detail = client.get(f"/api/review-runs/{run['id']}").json()
            if detail["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"检查未在 8 秒内到达终态（疑似卡在 leased 等 300s 租约）: {detail}")
        assert all(t.is_alive() for t in threads), "检查完成后 Worker 线程仍应存活"
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=5.0)

    assert detail["status"] == "completed"
    assert detail["jobs_summary"]["leased"] == 0
    assert detail["jobs_summary"]["pending"] == 0
    assert bad_attempts == 3

    cp1_job = superuser.execute(
        "SELECT status, attempt_count, error_message FROM app.review_jobs WHERE run_id = %s AND target_id = %s",
        (run["id"], cp_set["checkpoint_ids"][0]),
    ).fetchone()
    assert cp1_job["status"] == "failed"
    assert cp1_job["attempt_count"] == 3
    assert "should-not-leak-row-detail-xyz" not in (cp1_job["error_message"] or "")
    # BEFORE INSERT 触发器先于外键拦截不存在的 checkpoint_id，抛 RaiseException（或 ForeignKeyViolation）
    assert cp1_job["error_message"] in (
        "写回结果被数据库拒绝（RaiseException）",
        "写回结果被数据库拒绝（ForeignKeyViolation）",
    )

    findings = superuser.execute(
        "SELECT finding_type, level, checkpoint_id FROM app.review_findings WHERE run_id = %s",
        (run["id"],),
    ).fetchall()
    assert any(
        str(f["checkpoint_id"]) == cp_set["checkpoint_ids"][0]
        and f["finding_type"] == "check_failed"
        and f["level"] == "red"
        for f in findings
    )
    assert "should-not-leak-row-detail-xyz" not in caplog.text


def test_报价总价异常在写回前被拒绝_两种完成顺序都由报价任务兜底(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    bid_doc_id = uuid.UUID(client.get(f"/api/projects/{p['id']}/batches").json()[1]["documents"][0]["id"])
    cp_set = _seed_checkpoint_set(
        superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "red", "红线要点")],
    )

    def bad_quotes_fn(ctx: JobContext):
        return (
            [
                QuoteItemDraft(
                    row_type="grand_total",
                    bid_doc_id=bid_doc_id,
                    page_no=1,
                    extract_status="failed",
                )
            ],
            [],
        )

    # (a) 2 个 run_forever 线程并发跑：线程不死、检查到达终态、无任务停在 leased/pending
    run_a = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    handlers = JobHandlers(check_quotes=bad_quotes_fn)
    stop_event = threading.Event()
    threads = [
        threading.Thread(
            target=ReviewWorker(worker_db, worker_id=f"qt-w-{i}", handlers=handlers).run_forever,
            args=(stop_event,),
            kwargs={"poll_interval": 0.05},
        )
        for i in range(2)
    ]
    for t in threads:
        t.start()
    try:
        deadline = time.monotonic() + 8.0
        detail_a = None
        while time.monotonic() < deadline:
            assert all(t.is_alive() for t in threads), "Worker 线程因完成前校验拒收意外退出"
            detail_a = client.get(f"/api/review-runs/{run_a['id']}").json()
            if detail_a["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"检查 A 未在 8 秒内到达终态: {detail_a}")
        assert all(t.is_alive() for t in threads)
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=5.0)

    assert detail_a["status"] == "completed"
    assert detail_a["quotes"]["status"] == "failed"
    assert detail_a["jobs_summary"]["leased"] == 0
    assert detail_a["jobs_summary"]["pending"] == 0
    assert superuser.execute(
        "SELECT 1 FROM app.review_findings WHERE run_id = %s AND checkpoint_id IS NULL "
        "AND finding_type = 'check_failed' AND level = 'red'",
        (run_a["id"],),
    ).fetchone() is not None

    # (b1) 确定性：check_quotes 先于 check_checkpoint 执行 -> 前置校验当下拒收重排队直至 failed 并补写全局红灯 check_failed，不连累无辜要点任务
    run_b1 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    w1 = ReviewWorker(worker_db, worker_id="qt-det-b1", handlers=handlers)
    assert w1.run_once() is True  # prepare_run（跳过已解析页，建 check_checkpoint + check_quotes）
    qt_job_b1 = superuser.execute(
        "SELECT id FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_quotes'",
        (run_b1["id"],),
    ).fetchone()["id"]
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'qt-det-b1', "
        "lease_expires_at = now() + interval '60 seconds', heartbeat_at = now(), attempt_count = 1 WHERE id = %s",
        (qt_job_b1,),
    )
    w1._execute_claimed_job(uuid.UUID(ids["ta"]), qt_job_b1)  # 第 1 次写回被前置校验拒收 -> 重排队
    _drain(w1)  # 跑完剩余重试与 check_checkpoint
    detail_b1 = client.get(f"/api/review-runs/{run_b1['id']}").json()
    assert detail_b1["status"] == "completed"
    assert detail_b1["quotes"]["status"] == "failed"
    assert detail_b1["jobs_summary"]["leased"] == 0
    assert detail_b1["jobs_summary"]["pending"] == 0
    qt_row_b1 = superuser.execute(
        "SELECT status, error_message FROM app.review_jobs WHERE id = %s",
        (qt_job_b1,),
    ).fetchone()
    assert qt_row_b1["status"] == "failed"
    assert qt_row_b1["error_message"] == "写回结果未通过校验（ValueError）"
    cp_row_b1 = superuser.execute(
        "SELECT status FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (run_b1["id"],),
    ).fetchone()
    assert cp_row_b1["status"] == "succeeded"
    assert superuser.execute(
        "SELECT 1 FROM app.review_findings WHERE run_id = %s AND checkpoint_id IS NULL "
        "AND finding_type = 'check_failed' AND level = 'red'",
        (run_b1["id"],),
    ).fetchone() is not None

    # (b2a) 写回前检查各分包总价：有限价但报价返回空列表且无红灯 check_failed，check_quotes 作为最后一条任务
    p2 = _new_project(client)
    tender2 = _create_sealed_batch(client, p2["id"], "tender_init", [1])
    bid2 = _create_sealed_batch(client, p2["id"], "bid", [1])
    cp_set2 = _seed_checkpoint_set(
        superuser, ids["ta"], p2["id"], tender2["id"], ids["ua_tech"],
        locked=True, with_ceiling=True, checkpoints_spec=[("CP-001", "red", "红线要点")],
    )
    empty_handlers = JobHandlers(check_quotes=lambda ctx: ([], []))
    run_b2a = client.post(
        f"/api/projects/{p2['id']}/review-runs",
        json={"bid_batch_id": bid2["id"], "checkpoint_set_id": cp_set2["id"], "entry_mode": "formal"},
    ).json()
    w2a = ReviewWorker(worker_db, worker_id="qt-det-b2a", handlers=empty_handlers)
    assert w2a.run_once() is True  # prepare_run
    assert w2a.run_once() is True  # parse_page
    cp_job_b2a = superuser.execute(
        "SELECT id FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (run_b2a["id"],),
    ).fetchone()["id"]
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'qt-det-b2a', "
        "lease_expires_at = now() + interval '60 seconds', heartbeat_at = now(), attempt_count = 1 WHERE id = %s",
        (cp_job_b2a,),
    )
    w2a._execute_claimed_job(uuid.UUID(ids["ta"]), cp_job_b2a)  # 先完成 check_checkpoint
    _drain(w2a)  # check_quotes 作为最后一条任务 3 次未通过写回前校验 -> failed + 全局红灯 check_failed -> completed
    detail_b2a = client.get(f"/api/review-runs/{run_b2a['id']}").json()
    assert detail_b2a["status"] == "completed"
    assert detail_b2a["quotes"]["status"] == "failed"
    assert detail_b2a["jobs_summary"]["leased"] == 0
    assert detail_b2a["jobs_summary"]["pending"] == 0
    qt_row_b2a = superuser.execute(
        "SELECT status, error_message FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_quotes'",
        (run_b2a["id"],),
    ).fetchone()
    assert qt_row_b2a["status"] == "failed"
    assert qt_row_b2a["error_message"] == "写回结果未通过校验（ValueError）"
    assert superuser.execute(
        "SELECT 1 FROM app.review_findings WHERE run_id = %s AND checkpoint_id IS NULL "
        "AND finding_type = 'check_failed' AND level = 'red'",
        (run_b2a["id"],),
    ).fetchone() is not None

    # (b2b) 交换完成顺序：即使报价先返回空列表，也不能连累正常要点任务
    run_b2b = client.post(
        f"/api/projects/{p2['id']}/review-runs",
        json={"bid_batch_id": bid2["id"], "checkpoint_set_id": cp_set2["id"], "entry_mode": "formal"},
    ).json()
    w2b = ReviewWorker(worker_db, worker_id="qt-det-b2b", handlers=empty_handlers)
    assert w2b.run_once() is True  # prepare_run（跳过已解析页）
    qt_job_b2b = superuser.execute(
        "SELECT id FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_quotes'",
        (run_b2b["id"],),
    ).fetchone()["id"]
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'qt-det-b2b', "
        "lease_expires_at = now() + interval '60 seconds', heartbeat_at = now(), attempt_count = 1 WHERE id = %s",
        (qt_job_b2b,),
    )
    w2b._execute_claimed_job(uuid.UUID(ids["ta"]), qt_job_b2b)  # 先提交空报价（此时 check_checkpoint 仍为 pending）
    _drain(w2b)
    detail_b2b = client.get(f"/api/review-runs/{run_b2b['id']}").json()
    assert detail_b2b["status"] == "completed"
    assert detail_b2b["quotes"]["status"] == "failed"
    assert detail_b2b["findings_summary"]["check_failed"] == 1
    assert superuser.execute(
        "SELECT status, attempt_count FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (run_b2b["id"],),
    ).fetchone() == {"status": "succeeded", "attempt_count": 1}
    assert detail_b2b["finished_at"] is not None
    assert detail_b2b["jobs_summary"]["leased"] == 0
    assert detail_b2b["jobs_summary"]["pending"] == 0


def test_reap回收反复失败时兜底终止检查且不阻塞队列(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p_poison = _new_project(client)
    t1 = _create_sealed_batch(client, p_poison["id"], "tender_init", [1])
    b1 = _create_sealed_batch(client, p_poison["id"], "bid", [1])
    b1_doc_id = client.get(f"/api/projects/{p_poison['id']}/batches").json()[1]["documents"][0]["id"]
    cp1 = _seed_checkpoint_set(
        superuser, ids["ta"], p_poison["id"], t1["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "red", "红线要点")],
    )
    poison_run = client.post(
        f"/api/projects/{p_poison['id']}/review-runs",
        json={"bid_batch_id": b1["id"], "checkpoint_set_id": cp1["id"], "entry_mode": "formal"},
    ).json()

    worker = ReviewWorker(worker_db, handlers=JobHandlers(), worker_id="reap-worker")
    assert worker.run_once() is True  # prepare_run
    assert worker.run_once() is True  # parse_page（建成 check_checkpoint + check_quotes）
    # 直接让 check_quotes 成功但库里写入了 grand_total/failed 且无红灯 check_failed -> 构造毒丸检查
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'seed-q', lease_expires_at = now() + interval '60 seconds', "
        "attempt_count = 1 WHERE run_id = %s AND job_type = 'check_quotes'",
        (poison_run["id"],),
    )
    superuser.execute(
        "INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, extract_status) "
        "VALUES (%s, %s, 'bid_summary', 'grand_total', %s, 1, 'failed')",
        (ids["ta"], poison_run["id"], b1_doc_id),
    )
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'succeeded' WHERE run_id = %s AND job_type = 'check_quotes'",
        (poison_run["id"],),
    )
    # 最后一条 check_checkpoint 置为租约过期且重试耗尽
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'dead-poison', attempt_count = max_attempts, "
        "lease_expires_at = now() - interval '10 seconds' WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (poison_run["id"],),
    )

    # 另建一条正常检查跟在队列后面
    p_good = _new_project(client)
    t2 = _create_sealed_batch(client, p_good["id"], "tender_init", [1])
    b2 = _create_sealed_batch(client, p_good["id"], "bid", [1])
    cp2 = _seed_checkpoint_set(superuser, ids["ta"], p_good["id"], t2["id"], ids["ua_tech"], locked=True)
    good_run = client.post(
        f"/api/projects/{p_good['id']}/review-runs",
        json={"bid_batch_id": b2["id"], "checkpoint_set_id": cp2["id"], "entry_mode": "formal"},
    ).json()

    _drain(worker)
    poison_detail = client.get(f"/api/review-runs/{poison_run['id']}").json()
    assert poison_detail["status"] == "failed"
    assert poison_detail["finished_at"] is not None
    assert poison_detail["jobs_summary"]["leased"] == 0
    assert poison_detail["jobs_summary"]["pending"] == 0
    assert superuser.execute(
        "SELECT status FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (poison_run["id"],),
    ).fetchone()["status"] == "failed"

    good_detail = client.get(f"/api/review-runs/{good_run['id']}").json()
    assert good_detail["status"] == "completed"


def test_Worker线程意外退出时run_worker_pool抛错且main以非零退出码结束(dev_settings, monkeypatch, caplog):
    from bid_precheck import worker as worker_mod

    # 情形 1：run_forever 抛未捕获异常
    def boom_run_forever(self, stop_event, *, poll_interval=0.5):
        raise RuntimeError("pool-thread-boom-secret")

    monkeypatch.setattr(ReviewWorker, "run_forever", boom_run_forever)
    caplog.set_level(logging.INFO)
    caplog.clear()
    with pytest.raises(Exception) as exc_info:
        run_worker_pool(
            dev_settings.model_copy(update={"worker_concurrency": 1, "worker_poll_interval_seconds": 0.05}),
            handlers=JobHandlers(),
        )
    assert type(exc_info.value).__name__ == "WorkerPoolError"
    assert "pool-thread-boom-secret" not in caplog.text

    # 情形 2：run_forever 在 stop_event 未置位时提前静默返回 -> main 必须非零退出且不打「已安全退出」
    def early_return(self, stop_event, *, poll_interval=0.5):
        return None

    monkeypatch.setattr(ReviewWorker, "run_forever", early_return)
    monkeypatch.setattr(worker_mod, "Settings", lambda: dev_settings.model_copy(update={"worker_concurrency": 1}))
    caplog.clear()
    with pytest.raises(SystemExit) as sys_exit:
        worker_main()
    assert sys_exit.value.code != 0
    assert "后台 Worker 已安全退出" not in caplog.text


def test_fast_fail页在同一批文件再次发起检查时会被重读(client, data, superuser, worker_db):
    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [2])
    cp_set = _seed_checkpoint_set(superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"], locked=True)

    seen_r1: list[int] = []

    def parse_r1(ctx: JobContext) -> ParsedPageResult:
        assert ctx.page is not None
        seen_r1.append(ctx.page["page_no"])
        if ctx.page["page_no"] == 2:
            raise PageFastFail("这一页有大幅图片（可能是扫描件），图片里的内容系统还没有读，请人工核对")
        return ParsedPageResult(
            parse_route="native",
            page_content_sha256=hashlib.sha256(b"p1").hexdigest(),
            extracted_text="page 1 ok",
            bbox_index_json=[],
        )

    run1 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    _drain(ReviewWorker(worker_db, worker_id="ff-r1", handlers=JobHandlers(parse_page=parse_r1)))
    d1 = client.get(f"/api/review-runs/{run1['id']}").json()
    assert sorted(seen_r1) == [1, 2]
    assert d1["status"] == "completed"
    assert d1["pages"]["ok"] == 1 and d1["pages"]["fast_fail"] == 1

    # 第二轮复跑同一批文件并换正常解析处理器：第 1 页跳过，第 2 页重新解析并变为 ok
    seen_r2: list[int] = []

    def parse_r2(ctx: JobContext) -> ParsedPageResult:
        assert ctx.page is not None
        seen_r2.append(ctx.page["page_no"])
        return ParsedPageResult(
            parse_route="vlm",
            page_content_sha256=hashlib.sha256(b"p2-vlm").hexdigest(),
            extracted_text="page 2 vlm ok",
            bbox_index_json=None,
        )

    run2 = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    assert client.get(f"/api/review-runs/{run2['id']}").json()["pages"]["done"] == 0
    w2 = ReviewWorker(worker_db, worker_id="ff-r2", handlers=JobHandlers(parse_page=parse_r2))
    assert w2.run_once()  # prepare
    old_url = f"/api/review-runs/{run1['id']}"
    assert client.get(old_url).json()["page_history_unavailable"]
    _drain(w2)
    old = client.get(old_url).json()
    assert old["status"] == "completed" and old["page_history_unavailable"]
    assert old["pages"]["ok"] is None and old["pages"]["fast_fail"] is None
    doc_id = d1["pages"]["failed_pages"][0]["document_id"]
    for tail in ("", "/2"):
        url = f"/api/documents/{doc_id}/pages{tail}"
        assert client.get(url, params={"run_id": run1["id"]}).status_code == 409
        assert client.get(url, params={"run_id": run2["id"]}).status_code == 200
        assert client.get(url, params={"run_id": str(uuid.uuid4())}).status_code == 404
    d2 = client.get(f"/api/review-runs/{run2['id']}").json()
    assert seen_r2 == [2]
    assert d2["status"] == "completed"
    assert d2["pages"]["ok"] == 2 and d2["pages"]["fast_fail"] == 0


def test_任务重试按指数退避写入available_at_到期前不被领走(client, data, superuser, worker_db, dev_settings):
    # 配置校验：负数或 base > max 必被拒绝
    with pytest.raises(Exception, match="worker_retry_base_delay_seconds"):
        Settings(
            app_web_password=dev_settings.app_web_password,
            s3_access_key=dev_settings.s3_access_key,
            s3_secret_key=dev_settings.s3_secret_key,
            worker_retry_base_delay_seconds=-1.0,
        )
    with pytest.raises(Exception, match="worker_retry_max_delay_seconds"):
        Settings(
            app_web_password=dev_settings.app_web_password,
            s3_access_key=dev_settings.s3_access_key,
            s3_secret_key=dev_settings.s3_secret_key,
            worker_retry_base_delay_seconds=5.0,
            worker_retry_max_delay_seconds=2.0,
        )

    ids = data["ids"]
    login(client, "a_tech")
    p = _new_project(client)
    tender = _create_sealed_batch(client, p["id"], "tender_init", [1])
    bid = _create_sealed_batch(client, p["id"], "bid", [1])
    cp_set = _seed_checkpoint_set(
        superuser, ids["ta"], p["id"], tender["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "yellow", "测试退避")],
    )

    attempts = 0

    def flaky_cp(ctx: JobContext):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise RuntimeError("temporary-error")
        return []

    run = client.post(
        f"/api/projects/{p['id']}/review-runs",
        json={"bid_batch_id": bid["id"], "checkpoint_set_id": cp_set["id"], "entry_mode": "formal"},
    ).json()
    w = ReviewWorker(
        worker_db,
        worker_id="backoff-w",
        retry_base_delay=30,
        retry_max_delay=120,
        handlers=JobHandlers(check_checkpoint=flaky_cp),
    )
    assert w.run_once() is True  # prepare_run
    assert w.run_once() is True  # parse_page
    # 显式先跑 check_checkpoint，避免被 check_quotes 的出队顺序干扰
    cp_job_id = superuser.execute(
        "SELECT id FROM app.review_jobs WHERE run_id = %s AND job_type = 'check_checkpoint'",
        (run["id"],),
    ).fetchone()["id"]
    superuser.execute(
        "UPDATE app.review_jobs SET status = 'leased', worker_id = 'backoff-w', "
        "lease_expires_at = now() + interval '60 seconds', heartbeat_at = now(), attempt_count = 1 WHERE id = %s",
        (cp_job_id,),
    )
    def assert_delay(since, seconds):
        assert superuser.execute(
            "SELECT available_at BETWEEN %s + make_interval(secs => %s) "
            "AND clock_timestamp() + make_interval(secs => %s) AS delayed "
            "FROM app.review_jobs WHERE id = %s", (since, seconds, seconds, cp_job_id),
        ).fetchone()["delayed"]

    def make_due():
        superuser.execute(
            "UPDATE app.review_jobs SET available_at = now() WHERE id = %s", (cp_job_id,),
        )

    # 用数据库时钟夹住写入时刻，验证退避长度后直接推进到可领取状态。
    before = superuser.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"]
    w._execute_claimed_job(uuid.UUID(ids["ta"]), cp_job_id)
    assert attempts == 1
    assert_delay(before, 30)

    # 先消费 check_quotes，再验证退避期间 check_checkpoint 不会被提前领走
    assert w.run_once() is True  # check_quotes
    assert w.run_once() is False  # 退避未到期

    make_due()
    before = superuser.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"]
    assert w.run_once() is True
    assert attempts == 2
    assert_delay(before, 60)
    assert w.run_once() is False  # 退避未到期

    make_due()
    assert w.run_once() is True  # 第 3 次成功 -> completed
    assert attempts == 3
    detail = client.get(f"/api/review-runs/{run['id']}").json()
    assert detail["status"] == "completed"


def test_按租户公平调度_大租户不饿死小租户(client, data, superuser, worker_db):
    ids = data["ids"]
    # 租户甲先建含 4 页的检查
    login(client, "a_tech")
    pa = _new_project(client)
    ta = _create_sealed_batch(client, pa["id"], "tender_init", [1])
    ba = _create_sealed_batch(client, pa["id"], "bid", [4])
    cp_a = _seed_checkpoint_set(
        superuser, ids["ta"], pa["id"], ta["id"], ids["ua_tech"],
        locked=True, checkpoints_spec=[("CP-001", "yellow", "甲要点")],
    )
    run_a = client.post(
        f"/api/projects/{pa['id']}/review-runs",
        json={"bid_batch_id": ba["id"], "checkpoint_set_id": cp_a["id"], "entry_mode": "formal"},
    ).json()

    # 租户乙后建含 2 页的检查
    login(client, "b_admin")
    pb = _new_project(client)
    tb = _create_sealed_batch(client, pb["id"], "tender_init", [1])
    bb = _create_sealed_batch(client, pb["id"], "bid", [2])
    cp_b = _seed_checkpoint_set(
        superuser, ids["tb"], pb["id"], tb["id"], ids["ub_admin"],
        locked=True, checkpoints_spec=[("CP-001", "yellow", "乙要点")],
    )
    run_b = client.post(
        f"/api/projects/{pb['id']}/review-runs",
        json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_b["id"], "entry_mode": "formal"},
    ).json()

    # 让两家的 prepare_run 先完成（保证队列里同时有甲 4 页和乙 2 页，且甲全部早于乙）
    order: list[str] = []

    def tracking_parse(ctx: JobContext) -> ParsedPageResult:
        order.append("A" if str(ctx.tenant_id) == ids["ta"] else "B")
        return fake_parse_page(ctx)

    worker = ReviewWorker(worker_db, worker_id="fair-w1", handlers=JobHandlers(parse_page=tracking_parse))
    assert worker.run_once() is True  # prepare_run A
    assert worker.run_once() is True  # prepare_run B
    _drain(worker)

    # 6 条 parse_page 任务必须严格跨租户交替轮询（哪家先取决于模块级夹具中两家历史最近派发时间，均不得连续独占）
    assert order in (
        ["A", "B", "A", "B", "A", "A"],
        ["B", "A", "B", "A", "A", "A"],
    )

    login(client, "a_tech")
    assert client.get(f"/api/review-runs/{run_a['id']}").json()["status"] == "completed"
    login(client, "b_admin")
    assert client.get(f"/api/review-runs/{run_b['id']}").json()["status"] == "completed"


def _review_fixture(client, data, superuser, *, empty=False, ceiling=False, bid_pages=1):
    login(client, "a_tech")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    bid = _create_sealed_batch(client, pid, "bid", [bid_pages])
    doc = superuser.execute("SELECT id FROM app.documents WHERE batch_id = %s", (bid["id"],)).fetchone()["id"]
    cp = _seed_checkpoint_set(
        superuser, ids["ta"], pid, tender["id"], ids["ua_tech"], locked=False,
        checkpoints_spec=[] if empty else [("CP-001", "red", "资格要求")], with_ceiling=ceiling,
    )
    return pid, doc, {"bid_batch_id": bid["id"], "checkpoint_set_id": cp["id"], "entry_mode": "skip_stage1"}


@pytest.mark.parametrize("status", ["queued", "cancelled"])
def test_未启动轮次不得返回同批上一轮逐页记录(client, data, superuser, worker_db, status):
    pid, doc, body = _review_fixture(client, data, superuser, bid_pages=2)

    def parse(ctx):
        if ctx.page["page_no"] == 2:
            raise PageFastFail("这一页有大幅图片，请人工核对")
        return fake_parse_page(ctx)

    worker = ReviewWorker(worker_db, handlers=JobHandlers(parse_page=parse))
    url = f"/api/projects/{pid}/review-runs"
    first = client.post(url, json=body).json()["id"]
    _drain(worker)
    old = client.get(f"/api/review-runs/{first}").json()
    assert old["status"] == "completed" and old["pages"]["ok"] == 1
    assert old["pages"]["failed_pages"][0]["page_no"] == 2
    second = client.post(url, json=body).json()["id"]
    detail = f"/api/review-runs/{second}"
    if status == "cancelled":
        assert client.post(detail + "/cancel").status_code == 200
        _drain(worker)
    try:
        progress = client.get(detail).json()
        assert progress["status"] == status and progress["started_at"] is None
        assert progress["pages"] == {"total": 2, "done": 0, "ok": 0, "fast_fail": 0, "failed_pages": []}
        for suffix in ("", "/1"):
            pages = f"/api/documents/{doc}/pages{suffix}"
            assert client.get(pages).status_code == 200
            assert client.get(pages, params={"run_id": first}).status_code == 200
            response = client.get(pages, params={"run_id": second})
            assert response.status_code == 409
            assert response.json()["detail"] == "这轮检查尚未开始读取文件，暂无逐页记录"
    finally:
        if status == "queued":
            client.post(detail + "/cancel")
            _drain(worker)


def test_末条要点重试耗尽_完成被拒时仅回滚收尾并保留失败任务(client, data, superuser, worker_db, caplog):
    pid, doc, body = _review_fixture(client, data, superuser)
    run_id = client.post(f"/api/projects/{pid}/review-runs", json=body).json()["id"]
    attempts = []

    def fail_checkpoint(ctx):
        attempts.append(ctx.job_id)
        raise RuntimeError("模拟要点检查失败")

    worker = ReviewWorker(worker_db, handlers=JobHandlers(check_checkpoint=fail_checkpoint))
    assert worker.run_once()  # prepare_run
    assert worker.run_once()  # parse_page
    # 绕开正常报价写回前的校验，构造缺少报价红灯的历史数据。保留真实完成触发器。
    with superuser.transaction():
        superuser.execute(
            "UPDATE app.review_jobs SET status='leased', worker_id='seed-q', attempt_count=1, "
            "lease_expires_at=now()+interval '60 seconds' WHERE run_id=%s AND job_type='check_quotes'",
            (run_id,),
        )
        superuser.execute(
            "INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, extract_status) "
            "VALUES (%s, %s, 'bid_summary', 'grand_total', %s, 1, 'failed')",
            (data["ids"]["ta"], run_id, doc),
        )
        assert superuser.execute(
            "UPDATE app.review_jobs SET status='succeeded' WHERE run_id=%s AND job_type='check_quotes'",
            (run_id,),
        ).rowcount == 1

    _drain(worker)
    job = superuser.execute(
        "SELECT id, status, attempt_count, max_attempts FROM app.review_jobs "
        "WHERE run_id=%s AND job_type='check_checkpoint'", (run_id,),
    ).fetchone()
    assert job["status"] == "failed" and job["attempt_count"] == job["max_attempts"]
    assert attempts == [job["id"]] * job["max_attempts"]
    assert any(f"失败任务收尾异常 job_id={job['id']}" in r.message and "RaiseException" in r.message
               for r in caplog.records)
    # SAVEPOINT 内补写的要点红灯也应回滚。
    assert superuser.execute("SELECT 1 FROM app.review_findings WHERE run_id=%s", (run_id,)).fetchone() is None
    detail = client.get(f"/api/review-runs/{run_id}").json()
    assert detail["status"] == "failed" and detail["finished_at"] is not None
    assert detail["jobs_summary"]["leased"] == detail["jobs_summary"]["pending"] == 0


@pytest.mark.parametrize("empty", [True, False])
def test_空草稿或全部作废不得发起且不会冻结(client, data, superuser, empty):
    pid, _, body = _review_fixture(client, data, superuser, empty=empty)
    cp = body["checkpoint_set_id"]
    if not empty:
        superuser.execute("UPDATE app.checkpoints SET status='deprecated' WHERE checkpoint_set_id=%s", (cp,))
    resp = client.post(f"/api/projects/{pid}/review-runs", json=body)
    assert resp.status_code == 409 and "没有可检查的要求" in resp.text
    assert superuser.execute("SELECT status FROM app.checkpoint_sets WHERE id=%s", (cp,)).fetchone()["status"] == "draft"
    assert not superuser.execute("SELECT 1 FROM app.review_runs WHERE project_id=%s", (pid,)).fetchone()


@pytest.mark.parametrize("case", ["missing_amount", "wrong_source", "wrong_lot", "low", "page", "nan", "valid"])
def test_逐分包核实开标一览表总价及来源(client, data, superuser, worker_db, case):
    pid, doc, body = _review_fixture(client, data, superuser, ceiling=True)
    superuser.execute(
        "INSERT INTO app.tender_lot_limits (tenant_id,checkpoint_set_id,lot_code,max_ceiling_price) "
        "VALUES (%s,%s,'B',500)", (data["ids"]["ta"], body["checkpoint_set_id"]),
    )

    def quotes(ctx):
        return [
            QuoteItemDraft(bid_doc_id=doc, line_total=Decimal("300")),
            QuoteItemDraft(
                bid_doc_id=doc, lot_code="C" if case == "wrong_lot" else "B",
                line_total={"missing_amount": None, "nan": Decimal("NaN")}.get(case, Decimal("200")),
                source_table_type="price_breakdown" if case == "wrong_source" else "bid_summary",
                page_no=2 if case == "page" else 1, extract_status="low_confidence" if case == "low" else "ok",
            ),
        ], []

    run = client.post(f"/api/projects/{pid}/review-runs", json=body).json()["id"]
    _drain(ReviewWorker(worker_db, handlers=JobHandlers(check_quotes=quotes)))
    detail = client.get(f"/api/review-runs/{run}").json()
    valid = case == "valid"
    assert detail["status"] == "completed"
    assert detail["quotes"]["status"] == ("succeeded" if valid else "failed")
    assert detail["checkpoints"]["succeeded"] == 1
    assert detail["findings_summary"]["check_failed"] == (0 if valid else 1)
    assert superuser.execute(
        "SELECT count(*) AS n FROM app.quote_items WHERE run_id=%s", (run,)
    ).fetchone()["n"] == (2 if valid else 0)


@pytest.mark.parametrize("extra", [True, False])
def test_异常页码不能顶替缺页或卡在运行中(client, data, superuser, worker_db, extra):
    pid, doc, body = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{pid}/review-runs", json=body).json()["id"]
    w = ReviewWorker(worker_db, handlers=JobHandlers())
    assert w.run_once()  # prepare
    if not extra:
        assert w.run_once()  # 第 1 页处理完后，注入数量相同但页码错误的记录
        superuser.execute("UPDATE app.document_pages SET parse_status='pending' WHERE document_id=%s", (doc,))
    superuser.execute(
        "INSERT INTO app.document_pages(tenant_id,document_id,page_no,parse_status,parse_route,page_content_sha256) "
        "VALUES (%s,%s,2,'ok','native',repeat('a',64))", (data["ids"]["ta"], doc),
    )
    _drain(w)
    detail = client.get(f"/api/review-runs/{run}").json()
    assert detail["status"] == "failed" and detail["finished_at"]
    assert detail["jobs_summary"]["leased"] == detail["jobs_summary"]["pending"] == 0


def test_超时与旧的页面错误不暴露内部信息(client, data, superuser, worker_db):
    pid, doc, body = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{pid}/review-runs", json=body).json()["id"]
    w = ReviewWorker(worker_db, handlers=JobHandlers())
    assert w.run_once()
    superuser.execute(
        "UPDATE app.review_jobs SET status='leased',worker_id='private-host-777',attempt_count=max_attempts,"
        "lease_expires_at=now()-interval '1 second' WHERE run_id=%s AND job_type='parse_page'", (run,)
    )
    _drain(w)
    for old in (None, "租约超时且重试次数已用完（最后领取者：private-host-777）", "private-host-777 SQL text"):
        if old:
            superuser.execute("UPDATE app.document_pages SET error_message=%s WHERE document_id=%s", (old, doc))
        for url in [f"/api/review-runs/{run}", f"/api/documents/{doc}/pages", f"/api/documents/{doc}/pages/1"]:
            r = client.get(url)
            assert r.status_code == 200 and "人工核对" in r.text
            assert "private-host" not in r.text and "租约" not in r.text and "SQL text" not in r.text
            if old is None:
                assert "读取超时" in r.text


def test_单槽漏配不能假绿且所有查询回执一致(client, data, worker_db, superuser):
    pid, _, body = _review_fixture(client, data, superuser)
    base = f"/api/projects/{pid}/review-runs"
    queued = client.post(base, json=body).json()
    assert queued["execution_receipt"]["zero_executed"]
    _drain(ReviewWorker(worker_db))
    url = "/api/review-runs/" + queued["id"]
    run = client.get(url).json()
    results = client.get(url + "/results").json()
    assert run["status"] == "completed" and run["findings_summary"]["check_failed"] == 2
    receipt = run["execution_receipt"]
    assert receipt == results["execution_receipt"] == client.get(base).json()[0]["execution_receipt"]
    assert receipt["zero_executed"] and receipt["incomplete_check"]
    assert receipt["checkpoints_checked"] == 0 and receipt["checkpoints_failed"] == 1
    assert receipt["quotes_status"] == "failed"
    jobs = superuser.execute("SELECT attempt_count,error_message FROM app.review_jobs WHERE run_id=%s AND status='failed'",
                             (queued["id"],)).fetchall()
    assert len(jobs) == 2 and all(j["attempt_count"] == 1 and "尚未配置合规核查模型" in j["error_message"] for j in jobs)


@pytest.mark.parametrize("requirement", ["required", "unknown"])
def test_无任何限价时空报价写回仍被拒绝(client, data, superuser, worker_db, requirement):
    pid, _, body = _review_fixture(client, data, superuser)
    superuser.execute("UPDATE app.checkpoint_sets SET quote_requirement=%s WHERE id=%s",
                      (requirement, body["checkpoint_set_id"]))
    rid = client.post(f"/api/projects/{pid}/review-runs", json=body).json()["id"]
    _drain(ReviewWorker(worker_db, handlers=JobHandlers(check_quotes=lambda ctx: ([], []))))
    url = "/api/review-runs/" + rid
    result = client.get(url + "/results").json()
    f, = result["findings"]
    assert (f["finding_type"], f["level"], f["checkpoint_id"]) == ("check_failed", "red", None)
    r = result["execution_receipt"]
    assert r["quotes_status"] == "failed" and r["quotes_requirement"] == requirement and r["quotes_items_count"] == 0
    assert not r["zero_executed"] and r["incomplete_check"] and r["checkpoints_checked"] == 1
