"""生产检索链路回归，合成页面和本地模型替身。"""

import json
import re
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from bid_precheck.bm25_retrieval import (
    BM25BidIndex, BidChunk, chunk_bid_pages_contextual, is_toc_page, tokenize_bid,
)
from bid_precheck.config import Settings
from bid_precheck.llm_client import FakeModelClient, ModelOutputError, ModelTransientError
from bid_precheck.quote_engine import evaluate_quotes
from bid_precheck.stage3_prompts import (
    STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT,
)
from bid_precheck.stage3_reviewer import review_single_checkpoint
from bid_precheck.stage3_segment_scan import (
    batch_queries, build_indexed_pages, build_scan_user_prompt, fuse_s6a_with_llm, fuse_three_way,
    scan_bid_segments, segment_pages,
)
from bid_precheck.worker import JobContext, QuoteItemDraft, ReviewWorker, make_stage3_handlers


@pytest.fixture
def settings():
    return Settings(_env_file=None, app_web_password="test", s3_access_key="test", s3_secret_key="test",
                    llm_input_price_cny_per_1m=D(1000), llm_output_price_cny_per_1m=0,
                    llm_max_retries=0, stage3_llm_segment_scan_enabled=True, stage3_retrieval_top_k=10,
                    stage3_full_bid_prefix_enabled=False, stage3_batch_review_enabled=False)


DOC = str(uuid4())
TEXT = "我方承诺免费维修三十六个月。"
CP = dict(id=uuid4(), summary="质保期", severity="red", category="商务与合同",
          lineage_id=uuid4(), content_hash="a" * 64)


def page(no, text=TEXT, **extra):
    return dict(document_id=DOC, page_no=no, extracted_text=text, parse_route="vlm",
                page_content_sha256="b" * 64, **extra)


def test_领域关键词与标准号():
    for raw in ("符合ＩＳＯ／ＩＥＣ ２７００１要求", "IS027001", "ISO-27001:2022"):
        assert "iso27001" in tokenize_bid(raw)
    tokens = set(tokenize_bid("的 和 投标人 必须 提供 报价 资格 评审 审查 执行GB/T 12345标准 45Gbps 120日历天"))
    assert {"报价", "资格", "评审", "审查", "gbt12345", "45", "gbps", "120"} <= tokens
    assert not {"的", "和", "投标人", "必须", "提供"} & tokens


def test_目录不污染结构且章节隔离():
    toc = "目 录\n第二部分 商务\n一、交货期"
    assert is_toc_page(toc) and not is_toc_page("目录\n" + TEXT)
    pages = [
        page(3), page(1, "第一部分 技术\n一、资质\n序号 证书名称 有效期"),
        page(2, toc), page(4, parse_status="fast_fail"), page(5, "  "),
        dict(document_id="other", page_no=1, text=TEXT, status="native_ok"),
        dict(document_id="other", page_no=2, text=TEXT, status="vlm_readable"),
        dict(document_id="other", page_no=3, text=TEXT, status="ok"),
    ]
    chunks = chunk_bid_pages_contextual(pages)
    assert [c.page_no for c in chunks] == [1, 2, 3, 1, 2, 3]
    assert chunks[1].is_toc and chunks[2].prefix == "[章节: 第一部分 技术 / 一、资质 | 表头: 序号 证书名称 有效期]\n"
    assert all(not c.prefix for c in chunks[3:])
    assert [p.page_no for p in build_indexed_pages(pages)] == [c.page_no for c in chunks]


def test_行重叠及整页长行():
    lines = [str(i) * 79 for i in range(7)]
    first, second = chunk_bid_pages_contextual([page(1, "\n".join(lines))])
    assert first.body.splitlines() == lines[:5] and second.body.splitlines() == lines[4:]
    raw = "测试" * 480
    chunks = chunk_bid_pages_contextual([page(1, raw)])
    assert [c.body for c in chunks] == [raw[0:400], raw[320:720], raw[640:]]
    with pytest.raises(ValueError):
        chunk_bid_pages_contextual([], overlap=400)


def test_分域权重与同页聚合():
    base = BidChunk("a", 1, "技术要求", "报价", False)
    index = BM25BidIndex([base, replace(base, page_no=2, is_toc=True),
                          replace(base, page_no=3), replace(base, page_no=3)])
    ranked = index.search_pages("报价")
    assert [key for key, *_ in ranked] == [("a", 3), ("a", 1), ("a", 2)]
    assert ranked[0][1] == pytest.approx(1.25 * ranked[1][1])
    assert ranked[2][1] == pytest.approx(.40 * ranked[1][1])
    assert index.search_pages("报价", category="技术要求")[0][1] == pytest.approx(1.18 * ranked[0][1])
    assert index.search_pages("技术", top_k=1)[0][0] == ("a", 3)
    assert BM25BidIndex([replace(base, body="保修")]).search_pages("质保期")
    assert not index.search_pages("报价", top_k=0)


def test_切段与批次():
    pages = build_indexed_pages([page(i, "x" * i) for i in range(1, 15)])
    assert [len(s.pages) for s in segment_pages(pages)] == [12, 2]
    assert [len(s.pages) for s in segment_pages(pages[:4], max_chars=3)] == [2, 1, 1]
    batches = batch_queries([CP] * 15)
    assert [len(b) for b in batches] == [14, 1]
    assert batches[0][-1][0] == "C14" and batches[1][0][0] == "C01"


def test_同段预热成功后才并行并复用前缀(settings, monkeypatch):
    from bid_precheck import stage3_segment_scan as scan

    queries = [dict(CP, id=uuid4(), summary=f"要点{i}") for i in range(3)]
    pages = [page(1)]
    segment, = segment_pages(build_indexed_pages(pages))
    prefix = build_scan_user_prompt(segment, batch_queries(queries)[0]).split("<checkpoint ")[0]
    assert prefix.index("【投标文件页面片段】") < prefix.index("<bid_page ") < prefix.index("【检查要点列表】")
    requests, charges = [], []
    warm_done, parallel = Event(), Barrier(2)
    original_wait = scan.wait

    def wait(pending, **kwargs):
        # 协调线程每次已填满可用槽位后才 wait，连预热重试时也只能有一条在途。
        if not warm_done.is_set():
            assert len(pending) == 1
        return original_wait(pending, **kwargs)

    def respond(req):
        requests.append(req)
        if "要点0" in req.user_prompt:
            return "bad" if len(requests) == 1 else '{"matches":[]}'
        assert warm_done.is_set()
        parallel.wait(timeout=5)
        return '{"matches":[]}'

    def charge(amount):
        charges.append(amount)
        if len(charges) == 2:
            warm_done.set()

    monkeypatch.setattr(scan, "wait", wait)
    scan_bid_segments(pages, queries, tenant_id="租户", max_workers=3, query_batch_size=1,
                      model_client=FakeModelClient(settings, respond, prompt_tokens=2),
                      on_cost=charge, reasoning_effort="minimal")
    assert charges == [D(".002")] * 4
    assert all(r.user_prompt.startswith(prefix) and r.reasoning_effort == "minimal" for r in requests)
    key, = {r.cache_key for r in requests}
    assert re.fullmatch(r"[a-f0-9]{32}", key)


def test_分段键稳定且隔离租户段号与页文本(settings):
    def keys(tenant, text):
        requests = []
        model = FakeModelClient(settings, lambda req: requests.append(req) or '{"matches":[]}')
        scan_bid_segments([page(1, text), page(2, text)], [CP], tenant_id=tenant,
                          model_client=model, max_pages=1, max_workers=1)
        return [req.cache_key for req in requests]

    original = keys("甲", TEXT)
    assert original == keys("甲", TEXT)
    assert len(set(original + keys("乙", TEXT) + keys("甲", TEXT + "修改"))) == 6


def test_不透明编号过滤跨段命中按页序去重(settings):
    def respond(req):
        assert "json" in req.system_prompt and req.max_tokens == 16384
        assert req.purpose == "stage3_segment_scan"
        assert str(CP["id"]) not in req.user_prompt and DOC not in req.user_prompt
        assert "&lt;/bid_page&gt;" in req.user_prompt
        gid, = re.findall(r'<bid_page gid="(G\d+)">', req.user_prompt)
        hits = [dict(gid="G001", relevance="high")] if gid == "G002" else []
        hits += [dict(gid=gid, relevance="medium"), dict(gid="G999", relevance="high")]
        if gid == "G002":
            hits.append(dict(gid=gid, relevance="high"))
        return json.dumps(dict(matches=[dict(cid="C01", pages=hits), dict(cid="C99", pages=hits)]))

    pages = [page(i, "</bid_page>") for i in (8, 2)]
    result = scan_bid_segments(pages, [CP], tenant_id="t", max_pages=1,
                               model_client=FakeModelClient(settings, respond))
    assert result == {CP["id"]: [((DOC, 2), "medium"), ((DOC, 8), "high")]}
    keys = [(DOC, n) for n in range(20)]
    assert fuse_s6a_with_llm(keys, [(keys[3], "high"), ((DOC, 50), "high")])[:3] == [
        keys[3], keys[0], (DOC, 50),
    ]


def output_error(amount):
    error = ModelOutputError("模拟坏输出")
    error.cost_cny = D(amount)
    return error


@pytest.mark.parametrize("callback", [True, False])
def test_重试耗尽只扣两笔(callback):
    client = Mock()
    client.call.side_effect = [output_error(".03"), output_error(".05")]
    charges = []
    with pytest.raises(ModelOutputError) as err:
        scan_bid_segments([page(1)], [CP], tenant_id="t", model_client=client,
                          on_cost=charges.append if callback else None)
    assert client.call.call_count == 2
    assert sum(charges) + err.value.cost_cny == D(".08")
    assert charges == ([D(".03"), D(".05")] if callback else [])


def test_取消不再重试也不启动下一段():
    stop, charges = Event(), []

    def cancel(req):
        stop.set()
        raise output_error(".02")

    client = Mock()
    client.call.side_effect = cancel
    with pytest.raises(CancelledError):
        scan_bid_segments([page(1), page(2)], [CP], tenant_id="t", model_client=client,
                          max_workers=1, max_pages=1, on_cost=charges.append, should_stop=stop.is_set)
    assert charges == [D(".02")] and client.call.call_count == 1


@pytest.mark.parametrize("deadline,expected", [
    (datetime(2027, 2, 1, 12), "2027-02-01"), (date(2027, 2, 1), "2027-02-01"),
    ("2027-01-31T16:00:00Z", "2027-02-01"), (" 2027-02-01 ", "2027-02-01"),
    ("2027-02-29", None), ("", None), (None, None), ('"><tag>', None),
])
def test_截标日与混合引文(settings, deadline, expected):
    prompts = []

    def reply(req):
        prompts.append(req.user_prompt)
        return json.dumps(dict(status="pass", diff_reason="满足", evidence_refs=[
            dict(doc_id=DOC, page=i, quote=TEXT) for i in (1, 2)
        ]))

    result = review_single_checkpoint(CP, [page(1)], tenant_id="t", bid_deadline=deadline,
                                      model_client=FakeModelClient(settings, reply))
    attr = f' bid_deadline="{expected}"' if expected else ""
    assert prompts[0].endswith(f'<checkpoint severity="red"{attr}>{CP["summary"]}</checkpoint>')
    assert result.findings == []  # 第一条正文已核实，第二条未送入不再触发转人工
    assert all(s in STAGE3_CHECKPOINT_SYSTEM_PROMPT for s in ("严禁判 pass", "bid_deadline", "笼统承诺", "目录"))


def test_分类汇总仍查不一致与超限():
    total = QuoteItemDraft(line_total=D(100))
    category = replace(total, row_type="detail", line_total=D(40))
    subtotal = replace(category, row_type="subtotal", line_total=D(60))
    limits = [dict(lot_code="DEFAULT", max_ceiling_price=D(100))]
    assert not evaluate_quotes([total, category, subtotal], limits, {})
    finding, = evaluate_quotes([total, category, replace(subtotal, line_total=D(61))], limits, {})
    assert finding.level == "red" and "开标一览表小计汇总 101元" in finding.diff_reason
    assert "报价不一致" in finding.diff_reason and "缺少单价或数量" not in finding.diff_reason
    assert 'row_type="subtotal"' in STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT


@pytest.mark.parametrize("source,unit,qty", [
    ("price_breakdown", None, None), ("price_breakdown", None, D(2)),
    ("bid_summary", None, D(1)), ("bid_summary", D(2), None),
])
def test_缺单价数量仍报错(source, unit, qty):
    item = QuoteItemDraft(source_table_type=source, row_type="detail", line_total=D(100),
                          unit_price=unit, quantity=qty)
    failed, finding = evaluate_quotes([item], [], {})
    assert (failed.finding_type, failed.level) == ("check_failed", "red")
    assert "缺少单价或数量" in finding.diff_reason


def context():
    return JobContext(
        uuid4(), uuid4(), uuid4(), "check_checkpoint", CP["id"], 1, 3, uuid4(), uuid4(),
        False, Event(), Event(), checkpoint=CP, project_id=uuid4(),
    )


class RunDB:
    def __init__(self, ctx):
        self.ctx = ctx
        self.loads = 0
        self.checkpoints = [CP, dict(CP, id=uuid4()), dict(CP, id=uuid4(), summary="【平台另交】")]

    @contextmanager
    def tenant_tx(self, tenant_id):
        assert tenant_id == self.ctx.tenant_id
        yield self

    def execute(self, sql, args):
        ctx = self.ctx
        if "FROM app.projects" in sql:
            assert args == (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id)
            rows = [dict(bid_deadline="2027-01-31T16:00:00+00:00")]
        elif "FROM app.checkpoints" in sql:
            assert args == (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id)
            assert "status <> 'deprecated'" in sql
            rows = self.checkpoints
        elif "FROM app.review_runs" in sql:
            rows = []
        else:
            assert args == (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id)
            assert "p.parse_status='ok'" in sql
            self.loads += 1
            rows = [page(i, "质保期三年") for i in range(1, 12)] + [page(12)]
        return SimpleNamespace(fetchall=lambda: rows)


PASS_WITHOUT_EVIDENCE = '{"status":"pass","diff_reason":"满足","evidence_refs":[]}'


def test_并发同轮单次扫描且重试费用只记给发起者(settings):
    ctx = context()
    db = RunDB(ctx)
    scans, reviews = [], []

    def respond(req):
        if req.purpose == "stage3_segment_scan":
            scans.append(req.user_prompt)
            if len(scans) == 1:
                return "bad"
            return json.dumps(dict(matches=[dict(cid=cid, pages=[dict(gid="G012", relevance="high")])
                                            for cid in ("C01", "C02")]))
        reviews.append(req.user_prompt)
        return PASS_WITHOUT_EVIDENCE

    handlers = make_stage3_handlers(db, None, None, settings,
                                    model_client=FakeModelClient(settings, respond, prompt_tokens=3))
    barrier = Barrier(2)

    def check(cp):
        barrier.wait(timeout=5)
        return handlers.check_checkpoint(replace(ctx, checkpoint=cp))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(check, db.checkpoints[:2]))
    assert db.loads == 1 and len(scans) == 2 and len(reviews) == 2
    assert "平台另交" not in scans[0]
    assert all(TEXT in p and p.count("<untrusted_bid_page ") == 10
               and 'bid_deadline="2027-02-01"' in p for p in reviews)
    assert sorted(r.cost_cny for r in results) == [D(".003"), D(".009")]
    assert all(r.findings[0].level == "need_human" for r in results)


@pytest.mark.parametrize("mode", ["disabled", "legacy", "bad_output", "transient"])
def test_扫描回退与开关(settings, mode, caplog):
    ctx = context()
    db = RunDB(ctx)
    settings.stage3_retrieval_top_k = 1
    settings.stage3_llm_segment_scan_enabled = mode != "disabled"
    scans = []

    def respond(req):
        if req.purpose == "stage3_segment_scan":
            scans.append(req)
            if mode == "transient":
                raise ModelTransientError("不可打印原文")
            if mode == "bad_output":
                return "不可打印原文"
            raise AssertionError("不可打印原文")
        assert req.user_prompt.count("<untrusted_bid_page ") == 1
        assert "质保期三年" in req.user_prompt
        return PASS_WITHOUT_EVIDENCE

    handlers = make_stage3_handlers(db, None, None, settings,
                                    model_client=FakeModelClient(settings, respond, prompt_tokens=2))
    first = handlers.check_checkpoint(ctx)
    second = handlers.check_checkpoint(replace(ctx, checkpoint=db.checkpoints[1], cost_cny=D(0)))
    assert first.cost_cny == (D(".006") if mode == "bad_output" else D(".002"))
    assert second.cost_cny == D(".002")
    assert db.loads == 1 and len(scans) == {"disabled": 0, "bad_output": 2}.get(mode, 1)
    assert ("改用 BM25" in caplog.text) == (mode != "disabled")
    assert "不可打印原文" not in caplog.text


def test_十七轮交错不重复扫描(settings):
    ctx = context()
    db = RunDB(ctx)
    scans = []

    def respond(req):
        if req.purpose == "stage3_segment_scan":
            scans.append(1)
            return '{"matches":[]}'
        return PASS_WITHOUT_EVIDENCE

    handlers = make_stage3_handlers(db, None, None, settings, model_client=FakeModelClient(settings, respond))
    for run in [ctx] + [replace(ctx, run_id=uuid4()) for _ in range(16)] + [ctx]:
        handlers.check_checkpoint(run)
    assert db.loads == len(scans) == 17


def test_取消传到工作线程并保留已付费请求(settings):
    ctx = context()
    db = RunDB(ctx)
    calls = []

    def respond(req):
        calls.append(req.purpose)
        ctx.cancel_event.set()
        return "bad"

    handlers = make_stage3_handlers(db, None, None, settings,
                                    model_client=FakeModelClient(settings, respond, prompt_tokens=4))
    worker = ReviewWorker(db, handlers=handlers)
    worker._prepare_job_tx = Mock(return_value=ctx)
    worker._heartbeat_loop = Mock()
    worker._finalize_job_tx = Mock()
    worker._execute_claimed_job(ctx.tenant_id, ctx.job_id)
    final, result, error, _ = worker._finalize_job_tx.call_args.args
    assert isinstance(error, CancelledError) and result is None
    assert calls == ["stage3_segment_scan"] and final.cost_cny == D(".004")


def test_配置边界():
    for bad in (0, 21):
        with pytest.raises(ValidationError, match="stage3_retrieval_top_k"):
            Settings(_env_file=None, app_web_password="test", s3_access_key="test",
                     s3_secret_key="test", stage3_retrieval_top_k=bad)


def test_仅目录引文不得放行(settings):
    title = "一、营业执照及有效期证明"
    model = FakeModelClient(settings, json.dumps(dict(
        status="pass", diff_reason="材料齐备",
        evidence_refs=[dict(doc_id=DOC, page=1, quote=title)],
    )))
    result = review_single_checkpoint(CP, [page(1, "目录\n" + title)], tenant_id="t", model_client=model)
    assert result.findings[0].level == "need_human" and "目录" in result.findings[0].diff_reason


@pytest.mark.parametrize("lost", [False, True])
def test_取消时仅持有效租约者在关闭前结算(lost):
    worker = ReviewWorker(Mock())
    ctx = context()
    conn = Mock()
    job = dict(id=ctx.job_id, run_id=ctx.run_id, worker_id=worker.worker_id, job_type=ctx.job_type,
               target_id=ctx.target_id, status="leased", attempt_count=2 if lost else 1)
    run = dict(id=ctx.run_id, status="running", cancel_requested_at=datetime.now())
    conn.execute.return_value.fetchone.side_effect = [job, run]
    worker._cancel_job_and_maybe_run_in_tx = Mock()
    result = worker._lock_job_and_run_for_finalize(conn, ctx.tenant_id, ctx.job_id, 1, Mock(), cost_cny=D(".01"))
    assert result is None
    charges = [c.args[1] for c in conn.execute.call_args_list if "SET cost_cny" in c.args[0]]
    assert charges == ([] if lost else [(D(".01"), ctx.tenant_id, ctx.run_id)])
    assert worker._cancel_job_and_maybe_run_in_tx.call_count == int(not lost)


def test_并发在途失败也完整结算(settings):
    barrier = Barrier(2)

    def respond(req):
        barrier.wait(timeout=5)
        if 'gid="G001"' in req.user_prompt:
            raise ModelTransientError()
        return '{"matches":[]}'

    charges = []
    with pytest.raises(ModelTransientError):
        scan_bid_segments([page(1), page(2)], [CP], tenant_id="t", max_workers=2,
                          max_pages=1, model_client=FakeModelClient(settings, respond, prompt_tokens=7),
                          on_cost=charges.append)
    assert charges == [D(".007")]


def test_三路融合重复页只按首次排名计分():
    bm = [(DOC, n) for n in (8, 1, 4, 3, 2, 6, 7, 5, 9, 10, 11)]
    extra = (DOC, 12)
    vectors = [bm[7], extra, extra, bm[9], (DOC, 13)]
    assert fuse_three_way([bm[0], *bm, bm[8]], vectors, []) == [
        bm[7], bm[0], bm[9], *bm[1:7], bm[8], bm[10], extra, (DOC, 13),
    ]


def test_三路融合向量上限与分段命中():
    a, b, c = ("z", 1), ("y", 2), ("a", 3)
    assert fuse_three_way([a, b], [b, c], [], vector_weight=2) == [b, c, a]
    assert fuse_three_way([a, b], [c, (DOC, 4)], [], vector_weight=1, max_vector=1) == [a, c, b]
    assert fuse_three_way([a, b], [c], [], vector_weight=1.01) == [c, a, b]
    assert fuse_three_way([a], [b], [(c, "high")]) == [c, a, b]


@pytest.mark.parametrize("vectors,options", [
    ([], {}),
    ([(DOC, 4)], {"vector_weight": 0}),
    ([(DOC, 4)], {"vector_weight": -1}),
    ([(DOC, 4)], {"max_vector": 0}),
    ([(DOC, 4)], {"max_vector": -1}),
])
def test_三路融合禁用向量退回原两路(vectors, options):
    pages = [(DOC, 1), (DOC, 2), (DOC, 1)]
    hits = [((DOC, 3), "high")]
    assert fuse_three_way(pages, vectors, hits, **options) == fuse_s6a_with_llm(pages, hits)


@pytest.mark.parametrize("failed", [True, False])
def test_三路各自独占页与向量报错回退(settings, caplog, failed):
    ctx = context()
    calls = []
    settings.stage3_retrieval_top_k = 3
    assert settings.stage3_red_pass_recheck_enabled and settings.stage3_vector_rrf_weight == 0.35

    class DB(RunDB):
        def execute(self, sql, args):
            if "FROM app.document_chunks" in sql:
                assert "public.vector_dims" in sql and "p.parse_status='ok'" in sql
                assert args[1:4] == (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id)
                assert args[4:] == ("dual", 2, 20)
                return SimpleNamespace(fetchall=lambda: [dict(document_id=DOC, page_no=2)])
            if "FROM app.documents" in sql:
                return SimpleNamespace(fetchall=lambda: [
                    page(1, "质保期三年"), page(2, "乙方免费提供更换零件"), page(3, TEXT),
                ])
            return super().execute(sql, args)

    db = DB(ctx)
    for scope in ("non_bid_rule", "manual_seal", "platform_external"):
        db.checkpoints.append(dict(CP, id=uuid4(), summary="无需送审" + scope, structured_spec_json={"scope": scope}))

    def embed(texts, *, tenant_id):
        calls.append("embed")
        assert tenant_id == ctx.tenant_id and texts == [CP["summary"]]
        if failed:
            raise ModelTransientError("禁止打印的向量接口原文")
        return [[1.0, 0.0]]

    def respond(req):
        calls.append(req.purpose)
        if req.purpose == "stage3_segment_scan":
            assert "无需送审" not in req.user_prompt and "平台另交" not in req.user_prompt
            return json.dumps(dict(matches=[dict(cid="C01", pages=[dict(gid="G003", relevance="high")])]))
        # 单行扫描页的首行也会进入全书概览，检索命中只看实际送入的正文页。
        overview, _, body = req.user_prompt.partition("<untrusted_bid_page ")
        assert "2:乙方免费提供更换零件" in overview
        assert "质保期三年" in body and TEXT in body
        assert ('page="2"' in body) == (not failed)
        assert ("乙方免费提供更换零件" in body) == (not failed)
        return json.dumps(dict(status="pass", diff_reason="符合", evidence_refs=[dict(doc_id=DOC, page=3, quote=TEXT)]))

    handlers = make_stage3_handlers(db, None, None, settings, model_client=FakeModelClient(settings, respond),
                                    embedding_client=SimpleNamespace(model_name="dual", embed=embed))
    assert not handlers.check_checkpoint(ctx).findings
    assert calls == ["stage3_segment_scan", "embed", "stage3_checkpoint", "stage3_checkpoint_recheck"]
    assert ("向量检索不可用" in caplog.text) == failed
    assert "禁止打印的向量接口原文" not in caplog.text


def test_页面向量构建失败后仍可准备文字切片(settings, caplog):
    ctx = context()
    service = Mock(model_name="dual")
    service.embed.side_effect = ModelTransientError("不可打印的切片内容")
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [page(1)]
    db = Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    handlers = make_stage3_handlers(db, None, None, settings, model_client=None, embedding_client=service)
    handlers.prepare_run(ctx)
    service.embed.assert_called_once_with([TEXT], tenant_id=ctx.tenant_id)
    (_, _, chunks), = ctx.prepared_pages
    assert chunks[0].tokens and chunks[0].vector is None
    assert "不可打印的切片内容" not in caplog.text


@pytest.mark.parametrize("count", [0, 5, 11, 30])
@pytest.mark.parametrize("position", [1, 26, 51])
def test_直接证据不受间接证据数量和页序影响(count, position):
    key = (DOC, position)
    others = [(DOC, i) for i in range(1, 52) if i != position]
    hits = sorted([(p, "medium") for p in others[:count]] + [(key, "high")])
    assert fuse_s6a_with_llm(others[-20:], hits)[0] == key
    # 反向词面排序让低词面名次叠加最高的间接票。
    assert key in fuse_s6a_with_llm(others[:10][::-1], hits)[:10]
    assert fuse_s6a_with_llm([], [(key, "medium"), *hits, (key, "high")]).count(key) == 1


def test_向量权重连续改变排名且零权重完全排除():
    bm = [(DOC, i) for i in range(1, 11)]
    extra = (DOC, 99)
    rankings = [fuse_three_way(bm, [extra], [], vector_weight=w) for w in (0, 0.1, 1, 2)]
    assert rankings[0] == bm
    assert [row.index(extra) for row in rankings[1:]] == [10, 1, 0]
    # 交叉点为 16 / (15 + 5)，紧邻交叉点的两个权重也应生效。
    assert [fuse_three_way(bm, [extra], [], vector_weight=w).index(extra)
            for w in (0.7999, 0.8001)] == [5, 4]


@pytest.mark.parametrize("n", [49, 50, 51, 500])
def test_整书阈值与分段边界(n):
    from bid_precheck.stage3_reviewer import should_use_full_bid_prefix

    pages = [page(i) for i in range(1, n+1)]
    assert should_use_full_bid_prefix(pages) == (n <= 50)
    segments = segment_pages(build_indexed_pages(pages))
    assert [len(s.pages) for s in segments] == [12] * (n // 12) + ([n % 12] if n % 12 else [])
    assert [p.page_no for s in segments for p in s.pages] == list(range(1, n+1))


@pytest.mark.parametrize("rounds,limit,mode", [
    (16, 256, "normal"), (17, 256, "normal"), (17, 16, "forced"),
    (17, 16, "cancelled"), (17, 16, "completed"), (17, 16, "failed"),
    (1, 256, "restart"), (1, 256, "interrupted"),
])
def test_长书交错关键页和批审费用(settings, rounds, limit, mode):
    settings.stage3_batch_review_enabled = settings.stage3_full_bid_prefix_enabled = True
    settings.stage3_vector_rrf_weight = 0
    settings.llm_input_price_cny_per_1m = D(1)
    ctx = context()
    runs = [ctx] + [replace(ctx, run_id=uuid4()) for _ in range(rounds - 1)]
    ended, scans, batches = set(), [], []
    pages = [dict(page(i, TEXT if i == 51 else "质保期三年"), parse_route="native") for i in range(1, 52)]
    assert (DOC, 51) not in [p[0] for p in BM25BidIndex(chunk_bid_pages_contextual(pages)).search_pages(CP["summary"])]

    class DB(RunDB):
        def execute(self, sql, args):
            if "FROM app.review_runs" in sql:
                assert args[0] == ctx.tenant_id and all(f"'{s}'" in sql for s in ("completed", "cancelled", "failed"))
                return SimpleNamespace(fetchall=lambda: [dict(id=i) for i in args[1] if i in ended])
            if "FROM app.documents" in sql:
                self.loads += 1
                return SimpleNamespace(fetchall=lambda: pages)
            return super().execute(sql, args)

    db = DB(ctx)
    db.checkpoints = [dict(CP, id=uuid4(), code=f"K{i}") for i in range(3)]
    cids = ["C01", "C02", "C03"]
    cancel = Event()

    def respond(req):
        if req.purpose == "stage3_segment_scan":
            scans.append(req)
            if mode == "interrupted" and not cancel.is_set():
                cancel.set()
            hits = [dict(gid="G051", relevance="high")] if 'gid="G051"' in req.user_prompt else []
            return json.dumps(dict(matches=[dict(cid=cid, pages=hits) for cid in cids]))
        assert req.purpose == "stage3_checkpoint_batch"
        batches.append(req)
        assert TEXT in req.user_prompt and 'page="51"' in req.user_prompt
        assert 'candidate_pages="51" truncated="true"' in req.user_prompt
        return json.dumps(dict(results=[dict(cid=cid, status="gap", diff_reason="不符",
                                             evidence_refs=[dict(doc_id=DOC, page=51, quote=TEXT)]) for cid in cids]))

    model = FakeModelClient(settings, respond, prompt_tokens=40)
    embedding = Mock()

    def create():
        return make_stage3_handlers(db, None, None, settings, model_client=model, embedding_client=embedding,
                                    max_cached_runs=limit)

    handlers = create()

    def review(run, index):
        cp = db.checkpoints[index]
        job = replace(run, checkpoint=cp, target_id=cp["id"], job_id=uuid4())
        result = handlers.check_checkpoint(job)
        finding, = result.findings
        assert finding.checkpoint_id == cp["id"] and finding.evidence_refs_json[0]["bid_page"] == 51
        assert job.cost_cny == result.cost_cny
        return result.cost_cny

    if mode == "interrupted":
        stopped = replace(ctx, cancel_event=cancel, checkpoint=db.checkpoints[0])
        with pytest.raises(CancelledError):
            handlers.check_checkpoint(stopped)
        assert stopped.cost_cny == len(scans) * D("0.00004") > 0 and not batches
        scans.clear()
    for i, run in enumerate(runs):
        if i == 16 and mode in ("completed", "cancelled", "failed"):
            ended.add(runs[1].run_id)  # 比首轮新，按终态优先淘汰
        assert review(run, 0) == D("0.00024")
    if mode == "restart":
        handlers = create()
    reloads = int(mode in ("forced", "restart"))
    assert review(ctx, 1) == reloads * D("0.00024")
    assert review(ctx, 2) == 0
    assert len(scans) == 5 * (rounds + reloads)
    assert len(batches) == rounds + reloads
    assert db.loads == rounds + reloads + int(mode == "interrupted")
    embedding.embed.assert_not_called()
