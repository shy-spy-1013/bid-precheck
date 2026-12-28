"""M6-A 离线契约、真实 PDFium 与独立库 Worker 回归。"""

import hashlib
import io
import json
import math
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError
from pypdf import PdfWriter

from bid_precheck.config import Settings
from bid_precheck.llm_client import (
    FakeEmbeddingClient, FakeModelClient, ModelConfigError, ModelOutputError,
    ModelPermanentError, ModelRequest, ModelTransientError,
    OpenAICompatibleEmbeddingClient, OpenAICompatibleModelClient,
)
from bid_precheck.page_errors import GENERIC
from bid_precheck.pdf_cache import PdfDiskCache
from bid_precheck.pdf_parser import make_native_parse_handler
from bid_precheck.quote_engine import (
    _split_subtables, evaluate_quotes, extract_and_evaluate_quotes, normalize_lot_code, parse_chinese_amount,
    select_quote_candidate_pages,
)
from bid_precheck.retrieval import (
    _phrases, chunk_page_text, retrieve_candidate_pages, retrieve_vector_pages, tokenize_zh, upsert_page_chunks,
)
from bid_precheck.stage3_prompts import (
    STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT, STAGE3_BATCH_RECHECK_TAIL_PROMPT,
    STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT,
    STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_TAIL_PROMPT, STAGE3_VLM_PAGE_SYSTEM_PROMPT,
    CheckpointBatchReviewOutput, CheckpointReviewOutput, QuoteExtractOutput, VlmPageOutput,
)
from bid_precheck.stage3_reviewer import (
    _checkpoint_xml, _format_bid_overview, _normalize_quote, build_manual_checklist_findings, check_expired_certificates,
    build_static_bid_cache_key, checkpoint_tier, compute_base_fingerprint, manual_scope,
    plan_checkpoint_batches, plan_page_cluster_batches, review_bid_checkpoints, review_checkpoint_batch,
    review_single_checkpoint, should_use_full_bid_prefix,
)
from bid_precheck.storage import ObjectStorage
from bid_precheck.tender_worker import TenderExecution
from bid_precheck.vlm_parser import compute_vlm_page_sha256, parse_page_with_vlm, render_pdf_page_rgb
from bid_precheck.worker import (
    FindingDraft, JobContext, PageFastFail, ParsedPageResult, QuoteItemDraft, ReviewWorker, make_stage3_handlers,
)

from .conftest import login
from .test_f3_worker import _create_sealed_batch, _drain, _new_project, _seed_checkpoint_set
from .test_f4_pdf_parser import _make_text_page

DOC = uuid4()
CP = dict(id=uuid4(), lineage_id=uuid4(), summary="营业执照须有效", severity="red", content_hash="a"*64)
TEXT = "营业执照有效期至二〇二八年"
PAGE = dict(document_id=DOC, page_no=2, extracted_text=TEXT + "，开标一览表",
            page_content_sha256="b"*64, parse_route="vlm", bbox_index_json=None)
LIMITS = [dict(lot_code="DEFAULT", max_ceiling_price=D(100))]
TOTAL = QuoteItemDraft(bid_doc_id=DOC, page_no=2, line_total=D(90))
DETAIL = replace(TOTAL, source_table_type="price_breakdown", row_type="detail",
                 unit_price=D(60), quantity=D(2))
ROW = dict(source_table_type="bid_summary", row_type="grand_total", bid_doc_id=str(DOC),
           page_no=2, line_total="90.00", confidence="0.950", extract_status="ok")


@pytest.fixture
def settings(monkeypatch):
    for name in Settings.model_fields:
        if name.startswith(("llm_", "embedding_", "vlm_", "stage3_")):
            monkeypatch.delenv(name.upper(), raising=False)
    return Settings(_env_file=None, app_web_password="x", s3_access_key="x", s3_secret_key="x",
                    llm_api_key="test-llm", llm_input_price_cny_per_1m=D(1000),
                    embedding_api_key="test-embedding", llm_max_retries=0)


def test_配置与契约(settings):
    assert settings.stage3_vlm_reasoning_effort is None
    assert settings.effective_vlm_config() == (settings.llm_base_url, "test-llm", settings.llm_model)
    settings.vlm_api_key = "test-vision"
    settings.vlm_model = "image"
    assert settings.effective_vlm_config()[1:] == ("test-vision", "image")
    for key in ("test-vision", "test-embedding", "test-llm"):
        assert key not in repr(settings) + settings.model_dump_json()
    settings.vlm_enabled = False
    assert settings.effective_vlm_config() is None
    settings.embedding_api_key = " "
    with pytest.raises(ModelConfigError):
        OpenAICompatibleEmbeddingClient(settings)
    assert [hashlib.sha256(p.encode()).hexdigest() for p in (
        STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_VLM_PAGE_SYSTEM_PROMPT,
        STAGE3_QUOTE_EXTRACT_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT,
        STAGE3_RED_PASS_RECHECK_TAIL_PROMPT, STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT,
        STAGE3_BATCH_RECHECK_TAIL_PROMPT,
    )] == [
        "6a02e965343c59d22ce42166b7f33dbddb34a28c877cacdb6719ad9360a2c78e",
        "e10994790506c786dc77f46b0d29bf147f546cb853b506b47185b45759bde3da",
        "5b89d871668a732f6fcc7cf90e092d0d6c32daad9ce719c1c30e56b0d574cc84",
        "0d1d26aafe3277698480d917be8c3525a96df6e0951080f85c499586579ad409",
        "d8b95df6a4ced2a4bd7a8416d9a1857a3c0df8a6e43b7a26594c827a5e0d354e",
        "3b7a9066bb3cefc960caee8e7ca08d50315dfd1217d0f06694aa7e0785daa0b5",
        "9f7c6adcd55845f8d42d705c16d5616c97cfe4ac7ccb1777c5866ebbee8403ba",
    ]
    assert not VlmPageOutput(readable=True).footer_is_pure_boilerplate
    for schema, value in [
        (VlmPageOutput, {"readable": 1}),
        (CheckpointReviewOutput, dict(status="pass", diff_reason="好", extra=1)),
        (QuoteExtractOutput, {"items": [dict(ROW, lot_code=" ")]}),
    ]:
        with pytest.raises(ValidationError):
            schema.model_validate_json(json.dumps(value))


@pytest.mark.parametrize("prompt", [STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT])
def test_初审和复核只查客观缺项并豁免低风险条款(prompt):
    assert "或属于主观评分优劣判断" not in prompt
    for rule in ("不做评标打分或方案质量评价", "必含专题、子项或要素逐一列出并逐项核对",
                 '缺任意一项明确列名的子项或客观量化指标（人数/天数/证照/合同），必须判 "gap"',
                 "diff_reason 逐项写明已写哪几项、缺哪几项",
                 '全部列名子项均已写出对应内容、仅剩质量优劣评价时，才判 "pass"，不得判 "need_human"',
                 '前提不成立时直接判 "pass"，diff_reason 必须写「前提不适用」', "未主张享受的非强制优先采购/可选加分项",
                 'commercial 或 format 且 proof_required="none"', "整体接受合同条款且正文无相反冲突",
                 '字体字号/行距/电子包容量要求，直接判 "pass"，不得判 "need_human"'):
        assert rule in prompt


@pytest.mark.parametrize("prompt", [STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT])
def test_初审和复核从严核查模板中的红线(prompt):
    assert 'authority="reference_template" 且本身非 red、无 ★/▲ 时，仅核验是否缺必交表格/函件' in prompt
    assert "已定级为 red、涉及 ★ 或属 front_table/specific_requirement/unknown 的条款一律照常从严核查" in prompt


def test_初审和复核禁止用偏离表响应替代独立函件():
    assert (
        "明确要求单独提供承诺函/声明函或加盖公章时，仅在偏离表勾选「无偏离/响应」"
        '或概括响应不能替代，全书未见对应函件须判 "gap"'
    ) in STAGE3_CHECKPOINT_SYSTEM_PROMPT
    for tail in (STAGE3_RED_PASS_RECHECK_TAIL_PROMPT, STAGE3_BATCH_RECHECK_TAIL_PROMPT):
        assert "以偏离表响应替代明确要求的独立承诺函/声明函" in tail


def test_初审不得放行缺扫描件或遗漏关键交付环节的响应():
    prompt = STAGE3_CHECKPOINT_SYSTEM_PROMPT
    assert "明确要求随标附签章彩色扫描件或证件原件扫描件" in prompt
    assert '仅在正文提供纯文字格式页且全书可读扫描页均无对应扫描件，不得判 "pass"' in prompt
    gap = prompt.split('凡满足以下情形必须直接判 "gap"，不得保守判 "need_human"：', 1)[1].split('"need_human"：', 1)[0]
    assert "核心交付路径/前置验收地点与要求明显冲突、超期或缺失关键环节（即使同条其他次要要求已响应）" in gap


def test_批量初审和复核均须判定关键交付环节缺失():
    assert "核心交付路径/前置验收环节" in STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT
    assert "符合系统规则 gap 条件直接判 gap、不得保守判 need_human" in STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT
    assert "核心交付路径与前置验收环节冲突或缺失" in STAGE3_BATCH_RECHECK_TAIL_PROMPT
    assert '确有实锤才翻判 "gap"' in STAGE3_BATCH_RECHECK_TAIL_PROMPT


def test_初审和复核保留证照与标准编号():
    assert "涉及证照/标准时保留原文编号或代号" in STAGE3_CHECKPOINT_SYSTEM_PROMPT
    for tail in (STAGE3_RED_PASS_RECHECK_TAIL_PROMPT, STAGE3_BATCH_RECHECK_TAIL_PROMPT):
        assert "涉及证照/标准保留原文编号或代号" in tail


def test_各模式尾部不重复系统规则():
    for tail in (STAGE3_RED_PASS_RECHECK_TAIL_PROMPT, STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT,
                 STAGE3_BATCH_RECHECK_TAIL_PROMPT):
        assert "【一、安全与适用前提" not in tail
        assert "【二、区块效力与范围边界" not in tail


@pytest.mark.parametrize("raw,expected", [
    (None, None), ("90.00", "90.00"), (98000, "98000"), (0.98, "0.98"), (1e-7, "0.0000001"),
])
def test_报价数字串和空包号(raw, expected):
    row = dict(ROW, lot_code=None, unit_price=raw, quantity=raw, line_total=raw, confidence=raw)
    item = QuoteExtractOutput.model_validate_json(json.dumps(dict(items=[row]))).items[0]
    assert item.lot_code == "DEFAULT"
    assert item.unit_price == item.quantity == item.line_total == item.confidence == expected


@pytest.mark.parametrize("raw", [True, False, math.nan, math.inf, -math.inf, [], {}])
def test_报价拒收非法数字类型(raw):
    fields = ("unit_price", "quantity", "line_total", "confidence")
    row = dict(ROW, **dict.fromkeys(fields, raw))
    with pytest.raises(ValidationError) as exc:
        QuoteExtractOutput.model_validate_json(json.dumps(dict(items=[row])))
    assert {e["loc"] for e in exc.value.errors()} == {("items", 0, field) for field in fields}


@pytest.mark.parametrize("reason", [None, ""])
def test_仅通过时允许空理由(reason):
    review = CheckpointReviewOutput(status="pass", diff_reason=reason, evidence_refs=None)
    assert review.diff_reason == "投标文件已满足本条招标要求。"
    assert review.evidence_refs == []
    for status in ("gap", "need_human"):
        with pytest.raises(ValidationError):
            CheckpointReviewOutput(status=status, diff_reason=reason, evidence_refs=None)
    with pytest.raises(ValidationError):
        CheckpointReviewOutput(status="pass")


@pytest.mark.parametrize("level", ["", "none", "null", "pass", "  ", " nOnE ", "NULL ", " Pass "])
def test_单审和批审仅通过时归一化空等级(level):
    row = dict(level=level, status="pass", diff_reason="符合")
    assert CheckpointReviewOutput.model_validate_json(json.dumps(row)).level is None
    assert CheckpointBatchReviewOutput.model_validate_json(_batch_json(dict(row, cid="C01"))).results[0].level is None
    for status in ("gap", "need_human"):
        invalid = dict(row, status=status)
        with pytest.raises(ValidationError, match="literal_error"):
            CheckpointReviewOutput.model_validate_json(json.dumps(invalid))
        with pytest.raises(ValidationError, match="literal_error"):
            CheckpointBatchReviewOutput.model_validate_json(_batch_json(dict(invalid, cid="C01")))


def test_通过时仍拒绝未知等级():
    with pytest.raises(ValidationError, match="literal_error"):
        CheckpointReviewOutput(status="pass", level="green", diff_reason="符合")
    assert "status 为 pass 时 level 填 null" in STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT
    assert 'gap 的 level 按要点级别填 "red" 或 "yellow"，pass 填 null' in STAGE3_BATCH_RECHECK_TAIL_PROMPT


def _review_with_page(raw):
    ref = dict(doc_id=str(DOC), page=raw, quote=TEXT)
    payload = dict(status="pass", diff_reason="证照有效", evidence_refs=[ref])
    return CheckpointReviewOutput.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("raw,expected", [("5", 5), (" 12 ", 12)])
def test_证据页码和报价页行号兼容数字串(raw, expected):
    review = _review_with_page(raw)
    row = dict(ROW, page_no=raw, row_no=raw)
    item = QuoteExtractOutput.model_validate_json(json.dumps({"items": [row]})).items[0]
    for value in (review.evidence_refs[0].page, item.page_no, item.row_no):
        assert type(value) is int and value == expected


@pytest.mark.parametrize("raw,empty_row", [
    (None, True), (0, True), ("0", True), (" 0 ", True), ("000", True),
    (True, False), (False, False), (5.0, False), (0.0, False), (-1, False), ("-1", False),
    ("+5", False), ("5.0", False), ("第5页", False), ("５", False), ("", False),
])
def test_证据页码和报价页行号仅行号可空(raw, empty_row):
    with pytest.raises(ValidationError) as exc:
        _review_with_page(raw)
    assert exc.value.errors()[0]["loc"] == ("evidence_refs", 0, "page")
    for field in ("page_no", "row_no"):
        data = json.dumps({"items": [{**ROW, field: raw}]})
        if field == "row_no" and empty_row:
            assert QuoteExtractOutput.model_validate_json(data).items[0].row_no is None
            continue
        with pytest.raises(ValidationError) as exc:
            QuoteExtractOutput.model_validate_json(data)
        assert exc.value.errors()[0]["loc"] == ("items", 0, field)


def test_多模态仅用户消息(settings):
    sent = []

    def transport(request):
        sent.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"model": "test", "choices": [
            {"message": {"content": "{}"}, "finish_reason": "stop", "index": 0}
        ]})

    with closing(OpenAICompatibleModelClient(
        settings, http_client=httpx.Client(transport=httpx.MockTransport(transport))
    )) as client:
        req = ModelRequest("t", "系统", "正文")
        client.call(req)
        client.call(replace(req, images_base64=(("image/png", b"abc"), ("image/jpeg", b"def"))))
    assert sent[0][0] == sent[1][0] == {"role": "system", "content": "系统"}
    assert sent[0][1]["content"] == "正文"
    assert sent[1][1] == {"role": "user", "content": [
        {"type": "text", "text": "正文"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,ZGVm"}},
    ]}


@pytest.mark.parametrize("mode,error", [
    ("ok", None), ("missing", ModelOutputError), ("inf", ModelOutputError),
    (401, ModelPermanentError), (429, ModelTransientError),
])
def test_向量分批重排与脱敏(settings, mode, error):
    sizes = []

    def transport(request):
        batch = json.loads(request.content)["input"]
        sizes.append(len(batch))
        if isinstance(mode, int):
            return httpx.Response(mode, json={"error": "私密原文"})
        if mode == "inf":
            return httpx.Response(200, content=b'{"data":[{"index":0,"embedding":[1e999]}]}',
                                  headers={"content-type": "application/json"})
        rows = [dict(index=i, embedding=[int(t), 1]) for i, t in enumerate(batch)]
        return httpx.Response(200, json={"data": [] if mode == "missing" else rows[::-1]})

    with closing(OpenAICompatibleEmbeddingClient(
        settings, http_client=httpx.Client(transport=httpx.MockTransport(transport))
    )) as client:
        if error:
            with pytest.raises(error) as exc:
                client.embed(["1"], tenant_id="t")
            assert "私密原文" not in str(exc.value) and exc.value.__context__ is None
        else:
            vectors = client.embed(list(map(str, range(21))), tenant_id="t")
            assert sizes == [10, 10, 1]
            assert vectors == [[i, 1] for i in range(21)]


def _pdf():
    writer = PdfWriter()
    _make_text_page(writer, [(60, 600, "Bid response for X100", 12)])
    _make_text_page(writer, [], image_rect=(40, 60, 540, 740))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize("readable", [True, False])
def test_共用解析器_拆解只计图片费不切片(tmp_path, settings, readable):
    pdf = tmp_path / "tender.pdf"
    pdf.write_bytes(_pdf())
    cache = SimpleNamespace(acquire=lambda *args, **kwargs: nullcontext(pdf))
    answer = dict(readable=True, extracted_text=TEXT) if readable else dict(readable=False, unreadable_reason="模糊")
    model = FakeModelClient(settings, json.dumps(answer), prompt_tokens=4)
    embeddings = Mock(wraps=FakeEmbeddingClient())
    handlers = make_stage3_handlers(None, None, cache, settings, model_client=model,
                                    vlm_client=model, embedding_client=embeddings)
    worker = ReviewWorker(None, handlers=handlers, tender_model_client=model)
    execution = TenderExecution(worker, uuid4(), uuid4())
    execution.job = dict(batch_id=uuid4(), project_id=uuid4())
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [
        dict(document_id=DOC, file_name=pdf.name, page_no=n, sha256="x", storage_path="x",
             parse_status=None, extracted_text=None) for n in (1, 2)
    ]
    execution._active_tx = lambda: nullcontext(conn)
    execution._charge = Mock()
    native, scan = execution._pages()
    assert "Bid response for X100" in native.text
    assert (scan.parse_status, scan.text) == (("ok", TEXT) if readable else ("fast_fail", ""))
    execution._charge.assert_called_once_with(D(".004"))
    embeddings.embed.assert_not_called()
    assert not hasattr(execution, "cost_cny")


@pytest.mark.parametrize("kind,readable", [
    ("extract_tender", True), ("parse_addendum", True), ("extract_tender", False),
])
def test_集成_共用解析器_拆解与变更混合页计费(client, data, stage_db, dev_settings, superuser, kind, readable):
    login(client, "a_biz")
    pid = _new_project(client)["id"]
    base = f"/api/projects/{pid}"
    change = kind == "parse_addendum"
    if change:
        tender = _create_sealed_batch(client, pid, "tender_init", [1])
        _seed_checkpoint_set(superuser, data["ids"]["ta"], pid, tender["id"], data["ids"]["ua_biz"])
        batch = dict(batch_type="addendum", addendum_seq=1, official_issued_date="2026-12-20")
    else:
        batch = dict(batch_type="tender_init")
    bid = client.post(base + "/batches", json=batch).json()["id"]
    upload = client.put(f"/api/batches/{bid}/documents", content=_pdf(), headers={"X-File-Name": "input.pdf"})
    assert upload.status_code == 201, upload.text
    doc = upload.json()["id"]
    assert client.post(f"/api/batches/{bid}/seal").status_code == 200
    queued = (client.post(base + "/addendum-proposals", json={"batch_id": bid}) if change
              else client.post(base + "/tender-extractions"))
    assert queued.status_code == 201, queued.text

    settings = dev_settings.model_copy(update=dict(llm_input_price_cny_per_1m=D(1000)))
    answer = dict(readable=True, extracted_text=TEXT) if readable else dict(readable=False, unreadable_reason="模糊")
    vision = FakeModelClient(settings, json.dumps(answer), prompt_tokens=4)
    purposes = []

    def respond(request):
        purposes.append(request.purpose)
        if request.purpose == "stage1_extract_switches":
            return "{}"
        return '{"diff_items":[]}' if change else '{"checkpoints":[]}'

    model = FakeModelClient(settings, respond, prompt_tokens=7)
    storage = ObjectStorage(settings)
    with closing(PdfDiskCache(storage, root_dir=settings.pdf_cache_dir)) as cache:
        handlers = make_stage3_handlers(stage_db, storage, cache, settings, model_client=model,
                                        vlm_client=vision, embedding_client=FakeEmbeddingClient())
        assert ReviewWorker(stage_db, handlers=handlers, tender_model_client=model).run_once()
    job = superuser.execute(
        "SELECT job_kind,status,pages_done,cost_cny FROM app.tender_jobs WHERE id=%s", (queued.json()["id"],),
    ).fetchone()
    # 读图 .004（不可读也计费）+ 拆解一段 .007，只有初次拆解另计总开关 .007。
    assert purposes.count("stage1_extract_switches") == (0 if change else 1)
    assert job == dict(job_kind=kind, status="completed", pages_done=2, cost_cny=D(".011" if change else ".018"))
    pages = superuser.execute(
        "SELECT parse_route,parse_status FROM app.document_pages WHERE document_id=%s ORDER BY page_no", (doc,),
    ).fetchall()
    assert pages == [dict(parse_route="native", parse_status="ok"),
                     dict(parse_route="vlm" if readable else None, parse_status="ok" if readable else "fast_fail")]
    assert not superuser.execute("SELECT 1 FROM app.document_chunks WHERE document_id=%s", (doc,)).fetchone()


def test_像素指纹与扫描页路由(tmp_path, settings):
    pdf = tmp_path / "bid.pdf"
    pdf.write_bytes(_pdf())
    image = render_pdf_page_rgb(pdf, 2)
    assert image.mode == "RGB" and image.size == (1250, 1667)

    def digest(img, top=True, bottom=True):
        return compute_vlm_page_sha256(img, header_is_pure_boilerplate=top,
                                       footer_is_pure_boilerplate=bottom)

    original = Image.new("RGB", (40, 100), "white")
    changed = original.copy()
    changed.putpixel((10, 2), (0, 0, 0))
    assert digest(original) == digest(changed)
    assert digest(original, False) != digest(changed, False)
    changed.putpixel((10, 98), (0, 0, 0))
    assert digest(original) == digest(changed)
    assert digest(original, True, False) != digest(changed, True, False)

    cache = SimpleNamespace(acquire=lambda *args, **kwargs: nullcontext(pdf))
    ctx = SimpleNamespace(tenant_id="t", should_stop=lambda: False,
                          page=dict(PAGE, sha256="x", storage_path="x"))
    with pytest.raises(PageFastFail):
        make_native_parse_handler(None, cache, settings)(ctx)
    for text in ["文字变化前", "文字变化后"]:
        seen = []
        def respond(req, seen=seen, text=text):
            seen.append(req)
            return json.dumps(dict(readable=True, extracted_text=text))
        model = FakeModelClient(settings, respond, prompt_tokens=4)
        result = make_native_parse_handler(None, cache, settings, vlm_client=model)(ctx)
        assert seen[0].images_base64[0][1].startswith(b"\x89PNG")
        assert result.page_content_sha256 == digest(image, False, False)
        assert result.cost_cny == D(".004") and result.extracted_text == text
        assert result.bbox_index_json is None and result.parse_route == "vlm"


def _readable_scan(tmp_path, settings, text):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(_pdf())
    answer = json.dumps(dict(readable=True, extracted_text=text))
    model = FakeModelClient(settings, answer, prompt_tokens=4)
    return parse_page_with_vlm(pdf, 2, tenant_id="t", vlm_client=model, dpi=36)


@pytest.mark.parametrize("text", [
    "", "[模糊无法辨认]\n[模糊无法辨认]", " \t\n　|:---:|，。￥★",
    "附件 01：[模糊无法辨认]　\n￥＋。",
])
def test_VLM可读但有效文字不足仍转人工并计费(tmp_path, settings, text):
    with pytest.raises(PageFastFail) as exc:
        _readable_scan(tmp_path, settings, text)
    assert exc.value.reason == GENERIC
    assert exc.value.parse_route == "vlm"
    assert exc.value.cost_cny == D(".004")


@pytest.mark.parametrize("text", [
    "Q6 报价：[模糊无法辨认]元", "营业执照\n统一社会信用代码：[模糊无法辨认]",
    "维保承诺书\n驻场服务期限为一年\n落款：[模糊无法辨认]",
])
def test_VLM局部遮挡保留原文及费用(tmp_path, settings, text):
    result = _readable_scan(tmp_path, settings, text)
    assert isinstance(result, ParsedPageResult)
    assert result.parse_route == "vlm" and result.extracted_text == text
    assert result.cost_cny == D(".004")


@pytest.mark.parametrize("marks,valid_chars,readable", [
    (1, 150, True), (2, 119, False), (2, 120, True), (3, 150, False), (6, 150, False),
])
def test_VLM自报可读仍按模糊标记和有效字数判定(tmp_path, settings, marks, valid_chars, readable):
    text = "字" * valid_chars + "， \n[模糊无法辨认]" * marks
    if readable:
        result = _readable_scan(tmp_path, settings, text)
        assert result.extracted_text == text and result.cost_cny == D(".004")
    else:
        with pytest.raises(PageFastFail) as exc:
            _readable_scan(tmp_path, settings, text)
        assert exc.value.reason == GENERIC and exc.value.parse_route == "vlm"
        assert exc.value.cost_cny == D(".004")


@pytest.mark.parametrize("answer", ['{"readable":false,"unreadable_reason":"私密"}', "bad", 401, 429])
def test_坏页与重试(tmp_path, settings, answer):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(_pdf())

    def respond(req):
        if answer == 429:
            raise ModelTransientError("私密")
        if answer == 401:
            raise ModelPermanentError("私密")
        return answer

    with pytest.raises(ModelTransientError if answer == 429 else PageFastFail) as exc:
        parse_page_with_vlm(pdf, 2, tenant_id="t", vlm_client=FakeModelClient(settings, respond))
    assert "私密" not in str(exc.value)
    if answer != 429:
        assert exc.value.parse_route == "vlm"


@pytest.mark.parametrize("value,expected", [
    ("人民币壹佰陆拾伍万元整", "1650000.00"), ("壹亿零叁万零伍圆正", "100030005"),
    ("零元整", "0"), ("壹仟零壹拾元叁角伍分", "1010.35"), ("零元零玖分", ".09"),
    ("伍角整", ".5"), ("贰分", ".02"), ("壹拾元", "10"), ("拾元正", "10"),
    ("壹佰贰元", None), ("叁万万元", None), ("壹元整伍分", None), ("十块", None),
    ("元整", None), ("", None), (None, None), ("壹佰佰元整", None),
])
def test_大写(value, expected):
    assert parse_chinese_amount(value) == (D(expected) if expected else None)


@pytest.mark.parametrize("rows,kind,detail", [
    ([replace(TOTAL, amount_in_words="壹佰贰拾元整")], "ceiling_exceed", "大写"),
    ([replace(TOTAL, line_total=D(120), amount_in_words="玖拾元整")], "ceiling_exceed", "小写"),
    ([TOTAL, DETAIL], "ceiling_exceed", "单价汇总"),
    ([TOTAL, replace(DETAIL, unit_price=D(45), amount_in_words="壹佰贰拾元整")],
     "ceiling_exceed", "按大写"),
    ([TOTAL, replace(DETAIL, unit_price=D(40))], "quote_math", "改稿统一"),
    ([TOTAL, replace(DETAIL, unit_price=D(450))], "ceiling_exceed", "错位"),
    ([TOTAL, replace(DETAIL, unit_price=D("4.5"))], "quote_math", "错位"),
    ([TOTAL, replace(DETAIL, extract_status="failed")], "quote_math", "明细"),
    ([TOTAL, replace(DETAIL, row_type="subtotal", line_total=D(110))], "ceiling_exceed", "小计"),
    ([replace(TOTAL, extract_status="low_confidence")], "check_failed", "系统未完成核查"),
    ([replace(TOTAL, extract_status="failed")], "check_failed", "系统未完成核查"),
    ([], "check_failed", "系统未完成核查"),
    ([replace(TOTAL, source_table_type="price_breakdown")], "check_failed", "系统未完成核查"),
])
def test_报价判定(rows, kind, detail):
    f, = evaluate_quotes(rows, LIMITS, {(DOC, 2): "x"})
    assert f.finding_type == kind and detail in f.diff_reason
    assert f.level == ("need_human" if kind == "quote_math" else "red")
    if kind != "check_failed":
        assert f.evidence_refs_json == [dict(bid_doc_id=str(DOC), bid_page=2, page_content_sha256="x")]
    if kind == "ceiling_exceed":
        assert "超限" in f.diff_reason and "改稿统一" in f.diff_reason


def test_分包边界与局部失败():
    limits = [*LIMITS, dict(lot_code="B", min_abnormal_price=D(95), max_ceiling_price=D(120))]
    rows = [replace(TOTAL, line_total=D(101)), replace(TOTAL, lot_code="B"),
            replace(DETAIL, extract_status="failed")]
    findings = evaluate_quotes(rows, limits, {})
    assert {f.finding_type for f in findings} == {"ceiling_exceed", "quote_math"}
    assert any("低价" in f.diff_reason for f in findings)
    assert evaluate_quotes([replace(TOTAL, line_total=D(100))], LIMITS, {}) == []


@pytest.mark.parametrize("changed", [
    {"unit_price": "NaN"}, {"quantity": "0.00001"}, {"confidence": "1.1"},
    {"line_total": "1.001"}, {"unit_price": "100000000000000"},
    {"line_total": "10000000000000000"}, {"line_total": None}, {"confidence": "-1"},
])
def test_非法金额降级(settings, changed):
    model = FakeModelClient(settings, json.dumps(dict(items=[dict(ROW, **changed)])), prompt_tokens=2)
    items, findings, cost = extract_and_evaluate_quotes([PAGE], LIMITS, tenant_id="t", model_client=model)
    assert cost == D(".002") and items[0].extract_status == "failed"
    assert items[0].line_total is items[0].confidence is None
    assert findings[0].finding_type == "check_failed"


def test_分页归属与费用(settings):
    pages = [PAGE, dict(PAGE, page_no=3), dict(PAGE, page_no=4, extracted_text="封面")]
    assert select_quote_candidate_pages(pages) == pages[:2]
    model = FakeModelClient(settings, json.dumps(dict(items=[ROW])), prompt_tokens=3)
    items, findings, cost = extract_and_evaluate_quotes(
        pages, LIMITS, tenant_id="t", model_client=model, batch_size=1,
    )
    assert len(items) == 1 and cost == D(".006")
    assert findings[0].finding_type == "check_failed"


def _output_error(cost):
    error = ModelOutputError("模型输出不符合 JSON 或指定结构")
    error.cost_cny = D(cost)
    return error


def test_要点重试成功累计费用且无证据不放行(settings):
    answer = json.dumps(dict(status="pass", diff_reason=None, evidence_refs=None))
    attempts = iter([FakeModelClient(settings, "{}", prompt_tokens=3),
                     FakeModelClient(settings, answer, prompt_tokens=7)])
    model = Mock()
    model.call.side_effect = lambda request: next(attempts).call(request)
    result = review_single_checkpoint(CP, [PAGE], tenant_id="t", model_client=model)
    assert result.cost_cny == D(".010")
    assert result.findings[0].level == "need_human"
    first, second = model.call.call_args_list
    assert first == second


def test_要点重试耗尽抛出累计费用():
    model = Mock()
    last = _output_error(".007")
    model.call.side_effect = [_output_error(".003"), last]
    with pytest.raises(ModelOutputError) as err:
        review_single_checkpoint(CP, [PAGE], tenant_id="t", model_client=model)
    assert model.call.call_count == 2
    assert err.value is last and last.cost_cny == D(".010")


def test_报价每批单独重试并即时计费(settings):
    charges, calls = [], []

    def respond(request):
        calls.append((request, list(charges)))
        if len(calls) in (1, 3):
            return "{}"
        page_no = 2 if len(calls) == 2 else 3
        return json.dumps(dict(items=[dict(ROW, page_no=page_no)]))

    model = FakeModelClient(settings, respond, prompt_tokens=3)
    items, _, cost = extract_and_evaluate_quotes(
        [PAGE, dict(PAGE, page_no=3)], LIMITS, batch_size=1, tenant_id="t",
        model_client=model, on_cost=charges.append,
    )
    assert [i.page_no for i in items] == [2, 3]
    assert charges == [D(".003")] * 4 and cost == sum(charges)
    assert [paid for _, paid in calls] == [charges[:i] for i in range(4)]
    assert calls[0][0] == calls[1][0] and calls[2][0] == calls[3][0]


@pytest.mark.parametrize("callback", [True, False])
def test_报价重试耗尽上层合计不重复(callback):
    model, charges = Mock(), []
    last = _output_error(".007")
    model.call.side_effect = [_output_error(".003"), last]
    with pytest.raises(ModelOutputError) as err:
        extract_and_evaluate_quotes([PAGE], LIMITS, tenant_id="t", model_client=model,
                                    on_cost=charges.append if callback else None)
    assert model.call.call_count == 2 and err.value is last
    assert charges == ([D(".003"), D(".007")] if callback else [])
    assert sum(charges) + err.value.cost_cny == D(".010")


def test_报价失败后取消停止重试及后续批次():
    model, charges = Mock(), []
    model.call.side_effect = _output_error(".003")
    items, _, cost = extract_and_evaluate_quotes(
        [PAGE, dict(PAGE, page_no=3)], LIMITS, batch_size=1, tenant_id="t",
        model_client=model, on_cost=charges.append, should_stop=lambda: bool(charges),
    )
    assert model.call.call_count == 1 and items == []
    assert charges == [D(".003")] and cost == sum(charges)


@pytest.mark.parametrize("review", [review_single_checkpoint, extract_and_evaluate_quotes])
def test_非输出错误不触发额外重试(review):
    model = Mock()
    model.call.side_effect = ModelPermanentError("鉴权失败")
    args = (CP, [PAGE]) if review is review_single_checkpoint else ([PAGE], LIMITS)
    with pytest.raises(ModelPermanentError):
        review(*args, tenant_id="t", model_client=model)
    model.call.assert_called_once()


def test_报价两次失败后工作线程只结算两笔(settings):
    db, conn = Mock(), Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    conn.execute.return_value.fetchone.return_value = {"quote_requirement": "required"}
    conn.execute.return_value.fetchall.side_effect = [[PAGE], LIMITS, []]
    model = FakeModelClient(settings, "{}", prompt_tokens=3)
    handlers = make_stage3_handlers(db, None, None, settings, model_client=model)
    worker = ReviewWorker(db, handlers=handlers)
    ctx = JobContext(
        tenant_id=uuid4(), project_id=uuid4(), bid_batch_id=uuid4(), checkpoint_set_id=uuid4(),
        run_id=uuid4(), job_id=uuid4(), target_id=uuid4(), job_type="check_quotes", attempt_count=1,
        max_attempts=3, is_drill=False, cancel_event=Event(), lease_lost_event=Event(),
    )
    worker._prepare_job_tx = Mock(return_value=ctx)
    worker._heartbeat_loop = Mock()
    worker._finalize_job_tx = Mock()
    worker._execute_claimed_job(ctx.tenant_id, ctx.job_id)
    final_ctx, result, error, _ = worker._finalize_job_tx.call_args.args
    assert result is None and isinstance(error, ModelOutputError)
    assert final_ctx.cost_cny == D(".006")


def test_指纹与切片():
    refs = [dict(page_content_sha256=h, bid_doc_id="x", bid_page=2) for h in "bab"]
    expected = hashlib.sha256(b'["cp",["a","b"],"compliance_gap","red"]').hexdigest()
    assert compute_base_fingerprint("cp", refs, "compliance_gap", "red") == expected
    assert compute_base_fingerprint("cp", [{"page_content_sha256": h} for h in "ab"],
                                    "compliance_gap", "red") == expected
    assert chunk_page_text("  \n") == []
    assert chunk_page_text("01234567", chunk_size=5, overlap=2) == ["01234", "34567"]
    with pytest.raises(ValueError):
        chunk_page_text("a", chunk_size=5, overlap=5)
    words = tokenize_zh("开标一览表，最高限价 中小企业声明函；实质性响应！").split()
    assert {"开标一览表", "最高限价", "中小企业声明函", "实质性响应"} <= set(words)
    assert not set("，；！") & set(words)
    assert _phrases("GB/T-123 123.00 1,234,567.00") == ["GB/T-123"]
    v, w = FakeEmbeddingClient().embed(["x", "x"], tenant_id="t")
    assert v == w and math.isclose(math.hypot(*v), 1)


@pytest.mark.parametrize("status,severity,quote,level", [
    ("pass", "red", TEXT, None), ("gap", "red", TEXT, "red"),
    ("gap", "format", TEXT, "yellow"), ("need_human", "red", TEXT, "need_human"),
    ("pass", "red", "并不存在的营业执照原文", "need_human"),
    ("pass", "red", None, "need_human"), ("gap", "red", "营业执照", "need_human"),
])
def test_核查级别和引文(settings, status, severity, quote, level):
    refs = [dict(doc_id=str(DOC), page=2, quote=quote)] if quote else []
    model = FakeModelClient(settings, json.dumps(dict(status=status, level="yellow",
                            diff_reason="请核实", evidence_refs=refs)), prompt_tokens=8)
    result = review_single_checkpoint(dict(CP, severity=severity), [PAGE], tenant_id="t", model_client=model)
    assert result.cost_cny == D(".008")
    if level is None:
        assert result.findings == []
    else:
        f, = result.findings
        assert f.level == level and len(f.base_fingerprint) == 64
        if quote == TEXT:
            assert set(f.evidence_refs_json[0]) == {"bid_doc_id", "bid_page", "page_content_sha256", "bbox_json"}
            assert f.evidence_refs_json[0]["bbox_json"] is None
        else:
            assert not f.evidence_refs_json


def _review_quote(settings, page, quote, status="pass"):
    ref = dict(doc_id=str(DOC), page=2, quote=quote)
    answer = dict(status=status, diff_reason="请核实", evidence_refs=[ref])
    model = FakeModelClient(settings, json.dumps(answer))
    return review_single_checkpoint(CP, [page], tenant_id="t", model_client=model)


@pytest.mark.parametrize("quote,expected_lines", [
    ("深度报文检测引擎", [1, 2]),
    ("深度　报文检  \n\n     测引擎", [1, 2]),
    ("深度报文检 测引擎", [3]),  # 后面的精确命中优先于前面的跨行命中
])
def test_原生页引文按原文区间高亮(settings, quote, expected_lines):
    raw = "技术响应\n\n   支持深度报文检\n测引擎\n深度报文检 测引擎"
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    boxes = [[0, i, 10, i + 1] for i in range(len(lines))]
    index = [dict(start=raw.index(line), end=raw.index(line) + len(line), bbox=box)
             for line, box in zip(lines, boxes)]
    page = dict(PAGE, parse_route="native", extracted_text=raw, bbox_index_json=index)
    finding, = _review_quote(settings, page, quote, status="gap").findings
    assert finding.level == "red"
    evidence, = finding.evidence_refs_json
    assert evidence["bbox_json"] == [boxes[i] for i in expected_lines]


@pytest.mark.parametrize("quote,accepted", [
    ("质保期限为三年整", True), ("驻场服务期限为一年", True),
    ("我方承诺在项目验收合格后提供为期一年的驻场维保服务，并安排专职工程师负责日常巡检与故障处理", True),
    ("驻场服务一年" * 10, True), ("驻场服务一年" * 10 + "整", True),
    ("驻场服务一年" * 16 + " 保修服务", True), ("驻场服务一年" * 16 + " 保修服务期", False),
    ("营业执照", False), ("中华人民共和国", False), ("中华  人民\n\n共和国", False),
])
def test_引文按去空白后的长度核验(settings, quote, accepted):
    page = dict(PAGE, extracted_text=f"原文：{quote}。")
    result = _review_quote(settings, page, quote)
    if accepted:
        assert result.findings == []
    else:
        finding, = result.findings
        assert finding.level == "need_human" and not finding.evidence_refs_json


@pytest.mark.parametrize("tag", ["【平台另交】", "【封装前人工自检】"])
def test_人工自检不调模型(settings, tag):
    result = review_single_checkpoint(dict(CP, summary=tag + TEXT), [PAGE], tenant_id="t",
                                      model_client=None)
    assert result.cost_cny == 0 and result.findings[0].level == "need_human"
    assert result.findings[0].base_fingerprint
    muted = review_single_checkpoint(dict(CP, summary=tag + TEXT), [PAGE], tenant_id="t",
                                     model_client=None, emit_manual=False)
    assert muted.cost_cny == 0 and muted.findings == []


def test_自检分组优先结构范围并兼容旧标记():
    seal = dict(code="B", summary="【封装前人工自检】  签字 ", content_hash="b")
    other = dict(code="A", summary="加盖公章", structured_spec_json={"scope": "manual_seal"})
    external = dict(code="C", summary="【平台另交】上传附件", structured_spec_json={"scope": "in_bid"})
    assert manual_scope(dict(seal, structured_spec_json={"scope": "platform_external"})) == "platform_external"
    assert manual_scope(external) == "platform_external"
    assert build_manual_checklist_findings([]) == build_manual_checklist_findings([CP]) == []
    single, = build_manual_checklist_findings([external])
    assert single.checkpoint_snapshot_text == "【电子投标平台另交材料自检清单】（共 1 项）"
    assert single.diff_reason == "请登录电子投标平台，核对以下需在平台另交的材料是否已提交（共 1 项）：\n- C：上传附件"
    both = build_manual_checklist_findings([external, seal, CP, other])
    assert both == build_manual_checklist_findings([other, CP, seal, external])
    assert both[1] == single
    group_hash = hashlib.sha256('["manual_seal",["b","加盖公章"]]'.encode()).hexdigest()
    assert both[0] == FindingDraft(
        "compliance_gap", "need_human",
        "请在封装前逐项人工自检签字、盖章、骑缝章及电子签章是否齐全（共 2 项）：\n- A：加盖公章\n- B：签字",
        checkpoint_snapshot_text="【封装前签字盖章自检清单】（共 2 项）",
        base_fingerprint=compute_base_fingerprint(group_hash, [], "compliance_gap", "need_human"),
    )


@pytest.mark.parametrize("summary,requirement,scope,expected", [
    ("上传加密的电子投标文件", "", "in_bid", "platform_external"),
    ("投标操作", "按时递交电子投标文件", None, "platform_external"),
    ("电子投标文件须加密", "", None, "platform_external"),
    ("按投标工具提示上传", "", None, "platform_external"),
    ("提交电子投标文件", "", "non_bid_rule", None),
    ("【封装前人工自检】电子投标文件加密上传", "", "in_bid", "manual_seal"),
    ("电子投标文件中须附营业执照扫描件", "", None, None),
    ("上传电子投标文件", "须附营业执照扫描件", "in_bid", None),
    ("报价表", "电子投标文件须加密上传", None, None),
    ("按投标工具要求上传技术参数", "", None, None),
])
def test_电子上传分流排除实质内容和非投标规则(summary, requirement, scope, expected):
    cp = dict(CP, summary=summary, structured_spec_json=dict(scope=scope, requirement=requirement))
    assert manual_scope(cp) == expected


def test_电子上传只进平台清单且不入批():
    upload = dict(CP, code="A", summary="上传电子投标文件")
    external = dict(CP, id=uuid4(), code="B", summary="【平台另交】提交附件")
    checkpoints = [upload, external]
    finding, = build_manual_checklist_findings(checkpoints)
    assert finding.checkpoint_snapshot_text == "【电子投标平台另交材料自检清单】（共 2 项）"
    assert "A：上传电子投标文件" in finding.diff_reason and "B：提交附件" in finding.diff_reason
    assert not plan_checkpoint_batches(checkpoints)
    result = review_bid_checkpoints(checkpoints, [PAGE], tenant_id="t", model_client=None)
    assert result.results_by_cp_id[str(upload["id"])].findings == []
    direct = review_single_checkpoint(upload, [PAGE], tenant_id="t", model_client=None, emit_manual=True)
    assert "平台另交" in direct.findings[0].diff_reason


@pytest.mark.parametrize("tag", ["【封装前人工自检】", "【平台另交】"])
def test_清单摘要限长且未展示条目仍参与指纹(tag):
    group = [dict(code=f"C{i:02d}", summary=tag + " 核" + "对" * 48, content_hash=str(i)) for i in range(32)]
    f, = build_manual_checklist_findings(group[::-1])
    lines = f.diff_reason.splitlines()
    assert len(lines) == 32 and "共 32 项" in lines[0]
    assert lines[1] == "- C00：核" + "对" * 47 and lines[30].startswith("- C29：")
    assert lines[-1] == "……其余 2 项请对照招标要点表逐一核对"
    group[-1]["content_hash"] = "changed"
    changed, = build_manual_checklist_findings(group)
    assert f.diff_reason == changed.diff_reason and f.base_fingerprint != changed.base_fingerprint


def test_清单与缺总价红灯并存且指纹独立(settings):
    db, conn = Mock(), Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    checkpoints = [dict(CP, code="A", summary="说明页\n签名", structured_spec_json={"scope": "manual_seal"})]
    conn.execute.return_value.fetchone.return_value = {"quote_requirement": "required"}
    conn.execute.return_value.fetchall.side_effect = [[], LIMITS, checkpoints]
    handlers = make_stage3_handlers(db, None, None, settings, model_client=None)
    ctx = Mock(cost_cny=D(0), should_stop=lambda: False)
    failed, checklist = handlers.check_quotes(ctx).findings
    db.tenant_tx.assert_called_once_with(ctx.tenant_id)
    assert (failed.finding_type, failed.level) == ("check_failed", "red")
    assert failed.base_fingerprint == compute_base_fingerprint("global", [], "check_failed", "red")
    assert checklist.diff_reason.endswith("- A：说明页 签名")
    assert checklist == build_manual_checklist_findings(checkpoints)[0]
    assert checklist.base_fingerprint != compute_base_fingerprint("global", [], "compliance_gap", "need_human")


def test_集成_Worker每轮仅生成两张全局自检清单(client, data, worker_db, superuser, dev_settings):
    login(client, "a_biz")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    spec = [("B", "red", "【封装前人工自检】公章"), ("A", "format", "【封装前人工自检】签名"),
            ("C", "yellow", "【平台另交】提交附件")]
    cp = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"], checkpoints_spec=spec)
    batch = _create_sealed_batch(client, pid, "bid", [1])
    handlers = make_stage3_handlers(worker_db, None, None, dev_settings, model_client=None)
    handlers.parse_page = lambda ctx: ParsedPageResult("native", "b"*64, TEXT, [])
    worker = ReviewWorker(worker_db, handlers=handlers)
    expected = build_manual_checklist_findings([
        dict(code=code, summary=summary, content_hash=hashlib.sha256(f"{code}:{summary}".encode()).hexdigest())
        for code, _, summary in spec
    ])
    for _ in range(2):
        run = client.post(f"/api/projects/{pid}/review-runs", json=dict(
            bid_batch_id=batch["id"], checkpoint_set_id=cp["id"], entry_mode="formal",
        ))
        assert run.status_code == 201, run.text
        rid = run.json()["id"]
        _drain(worker)
        row = superuser.execute("SELECT status,cost_cny FROM app.review_runs WHERE id=%s", (rid,)).fetchone()
        assert row == dict(status="completed", cost_cny=None)  # 零费用轮次不触发记账
        rows = superuser.execute(
            """SELECT finding_type,level,diff_reason,checkpoint_id,checkpoint_lineage_id,
                      checkpoint_snapshot_text,evidence_refs_json,base_fingerprint
               FROM app.review_findings WHERE run_id=%s""", (rid,),
        ).fetchall()
        assert len(rows) == 2 and all(FindingDraft(**r) in expected for r in rows)
        assert len({r["base_fingerprint"] for r in rows}) == 2


def test_集成_三路召回与项目批次隔离(client, data, worker_db, superuser):
    login(client, "a_biz")
    tenant = data["ids"]["ta"]
    pid = _new_project(client)["id"]
    other = _new_project(client)["id"]
    fake = FakeEmbeddingClient()
    batches = []
    for project in [pid, pid, other]:
        batch = _create_sealed_batch(client, project, "bid", [3])["id"]
        doc = superuser.execute("SELECT id FROM app.documents WHERE batch_id=%s", (batch,)).fetchone()["id"]
        batches.append((batch, doc))
        with worker_db.tenant_tx(tenant) as conn:
            for n, text in enumerate(["营业执照", "AB-123", "技术服务承诺"], 1):
                conn.execute(
                    """INSERT INTO app.document_pages
                       (tenant_id,document_id,page_no,parse_status,parse_route,extracted_text,page_content_sha256)
                       VALUES (%s,%s,%s,'ok','native',%s,%s)""",
                    (tenant, doc, n, text, hashlib.sha256(text.encode()).hexdigest()),
                )
                args = dict(tenant_id=tenant, project_id=project, document_id=doc, page_no=n,
                            embedding_client=fake)
                assert upsert_page_chunks(conn, **args, extracted_text=text * 130) >= 1
                assert upsert_page_chunks(conn, **args, extracted_text=text) == 1
                assert upsert_page_chunks(conn, **args, extracted_text=text) == 1
    batch, doc = batches[0]
    with worker_db.tenant_tx(tenant) as conn:
        def retrieve(query, project=pid, **kw):
            return retrieve_candidate_pages(conn, tenant_id=tenant, project_id=project,
                                            bid_batch_id=batch, query_text=query, **kw)

        vector = fake.embed(["技术服务承诺"], tenant_id=tenant)[0]
        opts = dict(query_embedding=vector, embedding_model=fake.model_name)
        scope = dict(tenant_id=tenant, project_id=pid, bid_batch_id=batch)
        assert retrieve_vector_pages(conn, **scope, **opts, top_k=1) == [(str(doc), 3)]
        assert retrieve_vector_pages(conn, **scope, **dict(opts, query_embedding=[1, 2])) == []
        assert retrieve_vector_pages(conn, **scope, **dict(opts, embedding_model="other")) == []
        assert retrieve_vector_pages(conn, **dict(scope, project_id=other), **opts) == []
        assert retrieve("营业执照", project=other, **opts) == []
        assert retrieve("", query_embedding=vector, embedding_model="other") == []
        assert retrieve("", **opts, top_k=1)[0]["page_no"] == 3
        assert retrieve("AB-123")[0]["page_no"] == 2
        assert retrieve("营业执照")[0]["page_no"] == 1
        hits = retrieve("营业执照 AB-123", **opts)
        assert {p["document_id"] for p in hits} == {doc}
        assert sorted(p["page_no"] for p in hits) == [1, 2, 3]
        assert hits == retrieve("营业执照 AB-123", **opts)
        conn.execute("UPDATE app.document_chunks SET tokenizer_version='old' WHERE document_id=%s", (doc,))
        assert retrieve("营业执照 AB-123", **opts) == []


def test_集成_混合文件检查与复跑补片(client, data, dev_settings, worker_db, superuser):
    login(client, "a_biz")
    ids = data["ids"]
    pid = client.post("/api/projects", json={
        "name": f"M6-{uuid4().hex[:6]}", "bid_deadline": "2027-01-15T09:30:00+08:00",
    }).json()["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    cp = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"],
                              with_ceiling=True, checkpoints_spec=[("CP1", "red", CP["summary"])])
    batch = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()["id"]
    upload = client.put(f"/api/batches/{batch}/documents", content=_pdf(),
                        headers={"X-File-Name": "bid.pdf"})
    assert upload.status_code == 201, upload.text
    doc = upload.json()["id"]
    assert client.post(f"/api/batches/{batch}/seal").status_code == 200
    settings = dev_settings.model_copy(update=dict(llm_input_price_cny_per_1m=D(1000),
                                                   llm_output_price_cny_per_1m=D(0),
                                                   stage3_full_bid_max_pages=1,
                                                   stage3_llm_segment_scan_enabled=True,
                                                   stage3_red_pass_recheck_enabled=True))
    calls = []

    def respond(req):
        calls.append(req.purpose)
        if req.purpose == "stage3_vlm_page":
            return json.dumps(dict(readable=True, extracted_text=TEXT + "\n认证证书有效期至2026年12月31日\n开标一览表 投标总价4000000元"))
        if req.purpose == "stage3_segment_scan":
            return json.dumps(dict(matches=[dict(cid="C01", pages=[dict(gid="G002", relevance="high")])]))
        if req.purpose in ("stage3_checkpoint", "stage3_checkpoint_recheck"):
            assert TEXT in req.user_prompt
            status = "need_human" if not i else ("pass" if req.purpose == "stage3_checkpoint" else "gap")
            return json.dumps(dict(status=status, diff_reason="核对证照",
                                   evidence_refs=[dict(doc_id=doc, page=2, quote=TEXT)]))
        assert req.purpose == "stage3_quote_extract"
        return json.dumps(dict(items=[dict(ROW, bid_doc_id=doc, line_total="4000000.00")]))

    model = FakeModelClient(settings, respond, prompt_tokens=10)
    storage = ObjectStorage(settings)
    with closing(PdfDiskCache(storage)) as cache:
        handlers = make_stage3_handlers(worker_db, storage, cache, settings, model_client=model,
                                        vlm_client=model, embedding_client=FakeEmbeddingClient())
        worker = ReviewWorker(worker_db, handlers=handlers)
        for i in range(2):
            calls.clear()
            run = client.post(f"/api/projects/{pid}/review-runs", json=dict(
                bid_batch_id=batch, checkpoint_set_id=cp["id"], entry_mode="formal",
            ))
            assert run.status_code == 201, run.text
            rid = run.json()["id"]
            _drain(worker)
            row = superuser.execute("SELECT status,cost_cny FROM app.review_runs WHERE id=%s", (rid,)).fetchone()
            assert row == dict(status="completed", cost_cny=D(".04"))
            assert calls.count("stage3_segment_scan") == 1
            assert calls.count("stage3_checkpoint_recheck") == i
            assert calls.count("stage3_vlm_page") == 1 - i
            assert not superuser.execute(
                "SELECT 1 FROM app.review_jobs WHERE run_id=%s AND status<>'succeeded'", (rid,)
            ).fetchone()
            pages = superuser.execute(
                "SELECT parse_route,bbox_index_json FROM app.document_pages WHERE document_id=%s ORDER BY page_no",
                (doc,),
            ).fetchall()
            assert [p["parse_route"] for p in pages] == ["native", "vlm"]
            assert pages[0]["bbox_index_json"] and pages[1]["bbox_index_json"] is None
            assert superuser.execute(
                "SELECT count(*) AS n FROM app.document_chunks WHERE document_id=%s AND embedding IS NOT NULL",
                (doc,),
            ).fetchone()["n"] == 2
            findings = superuser.execute("SELECT * FROM app.review_findings WHERE run_id=%s", (rid,)).fetchall()
            assert {(f["finding_type"], f["level"]) for f in findings} == {
                ("compliance_gap", "yellow"), ("ceiling_exceed", "red"), ("compliance_gap", "red" if i else "need_human"),
            }
            cert, = [f for f in findings if f["level"] == "yellow"]
            assert cert["checkpoint_id"] is cert["checkpoint_lineage_id"] is None
            assert "2026-12-31" in cert["diff_reason"] and cert["evidence_refs_json"][0]["bid_page"] == 2
            assert cert["base_fingerprint"] == compute_base_fingerprint(
                "global", cert["evidence_refs_json"], "compliance_gap", "yellow")
            assert all(len(f["base_fingerprint"]) == 64 and f["evidence_refs_json"] for f in findings)
            assert all("quote" not in ref for f in findings for ref in f["evidence_refs_json"])
            if not i:
                superuser.execute("DELETE FROM app.document_chunks WHERE document_id=%s", (doc,))


def test_尾差容忍不改变限价():
    row = replace(DETAIL, quantity=D(1), unit_price=D("90.01"))
    assert evaluate_quotes([TOTAL, row], LIMITS, {}) == []
    limits = [dict(lot_code="DEFAULT", max_ceiling_price=D("90.00"))]
    assert evaluate_quotes([TOTAL, row], limits, {})[0].finding_type == "ceiling_exceed"
    assert parse_chinese_amount("零元零角零分") == D("0.00")


def test_处理器事务边界与原生坐标(settings, tmp_path):
    settings.stage3_batch_review_enabled = False
    settings.stage3_full_bid_prefix_enabled = False
    active = False
    external_calls = []
    settings.stage3_segment_scan_reasoning_effort = "low"
    settings.stage3_vlm_reasoning_effort = "none"
    settings.stage3_quote_reasoning_effort = "minimal"
    settings.stage3_low_risk_reasoning_effort = "none"
    page = dict(PAGE, parse_route="native", bbox_index_json=[
        dict(start=0, end=len(TEXT), bbox=[0, 0, 1, 1])
    ])

    class DB:
        @contextmanager
        def tenant_tx(self, tenant_id):
            nonlocal active
            assert not active
            active = True
            try:
                yield self
            finally:
                active = False

        def execute(self, sql, args):
            assert active
            if "SELECT quote_requirement" in sql:
                return SimpleNamespace(fetchone=lambda: {"quote_requirement": "required"})
            if "FROM app.checkpoints" in sql:
                rows = [CP]
            else:
                rows = LIMITS if "tender_lot_limits" in sql else [page]
            return SimpleNamespace(fetchall=lambda: rows)

    class Embeddings(FakeEmbeddingClient):
        def embed(self, texts, *, tenant_id):
            external_calls.append(("embed", active))
            return super().embed(texts, tenant_id=tenant_id)

    def respond(req):
        external_calls.append((req.purpose, active))
        assert req.reasoning_effort == {
            "stage3_segment_scan": "low", "stage3_vlm_page": "none",
            "stage3_quote_extract": "minimal", "stage3_checkpoint": None,
        }[req.purpose]
        if req.purpose == "stage3_segment_scan":
            return '{"matches":[]}'
        if req.purpose == "stage3_vlm_page":
            return json.dumps(dict(readable=True, extracted_text=TEXT))
        if req.purpose == "stage3_quote_extract":
            return json.dumps(dict(items=[dict(ROW, line_total="101.00")]))
        return json.dumps(dict(status="gap", diff_reason="请核实",
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(_pdf())
    cache = SimpleNamespace(acquire=lambda *args, **kwargs: nullcontext(pdf))
    ctx = JobContext(
        tenant_id=uuid4(), project_id=uuid4(), bid_batch_id=uuid4(), checkpoint_set_id=uuid4(),
        run_id=uuid4(), job_id=uuid4(), target_id=uuid4(), job_type="parse_page", attempt_count=1,
        max_attempts=3, is_drill=False, cancel_event=Event(), lease_lost_event=Event(), checkpoint=CP,
        page=dict(PAGE, sha256="x", storage_path="x"),
    )
    model = FakeModelClient(settings, respond, prompt_tokens=7)
    handlers = make_stage3_handlers(DB(), None, cache, settings, model_client=model,
                                    vlm_client=model, embedding_client=Embeddings())
    handlers.prepare_run(ctx)
    assert handlers.parse_page(ctx).parse_route == "vlm"
    assert ctx.cost_cny == D(".007")
    assert len(ctx.prepared_pages) == 2
    checkpoint = handlers.check_checkpoint(ctx)
    assert "quote" not in checkpoint.findings[0].evidence_refs_json[0]
    assert checkpoint.findings[0].evidence_refs_json[0]["bbox_json"] == [[0, 0, 1, 1]]
    quote = handlers.check_quotes(ctx)
    assert quote.findings[0].base_fingerprint and quote.cost_cny == D(".007")
    assert len(external_calls) == 7 and not any(inside for _, inside in external_calls)
    ctx.checkpoint = dict(CP, summary="【平台另交】")
    assert handlers.check_checkpoint(ctx).findings == []
    assert len(external_calls) == 7


def test_规范分包键():
    groups = {
        "DEFAULT": [None, "", "  ", "de Fault"],
        "LOT-1": ["第1包", "第 1 包", "第０１包", "1包", "01包", "包1", "分包1", "第1分包",
                  "标段1", "第1标段", "标包1", "第1标包", "1", "01", "LOT-1", "lot1",
                  "第一包", "一包", "包一", "第壹包"],
        "LOT-2": ["包二", "第2包", "2"],
        "LOT-12": ["第十二标段", "拾贰包", "壹拾贰包"],
        "LOT-99": ["第九十九包", "玖拾玖包"],
        "LOT-B": ["B", "b包", "第Ｂ包", "包B", "标段B", "分包b", "lot-B"],
        "核心设备包": ["核心 设备包"], "AB包": ["ab包"], "设备1包": ["设备1包"],
        "一百包": ["一百包"], "第1包附件": ["第1包附件"],
    }
    for expected, aliases in groups.items():
        for code in aliases:
            assert normalize_lot_code(code) == expected, code


@pytest.mark.parametrize("digits", ["十一二三四五六七八九", "拾壹贰叁肆伍陆柒捌玖"])
def test_中文分包号全范围(digits):
    for number in range(1, 100):
        tens, ones = divmod(number, 10)
        text = digits[tens] if tens > 1 else ""
        if tens:
            text += digits[0]
        if ones:
            text += digits[ones]
        assert normalize_lot_code(f"第{text}标段") == f"LOT-{number}"


def test_旧限价仅预算时逐包核查总价和缺报():
    limits = [dict(lot_code=code, budget_amount=D(120000), max_ceiling_price=None) for code in ("01", "02")]
    first = replace(TOTAL, lot_code="第1包", line_total=D(120000))
    second = replace(first, lot_code="包二", line_total=D("120000.01"))
    assert evaluate_quotes([first], limits[:1], {}) == []
    for rows, required in [([], limits[:1]), ([first], limits)]:
        missing, = evaluate_quotes(rows, required, {})
        assert (missing.finding_type, missing.level) == ("check_failed", "red")
    over, = evaluate_quotes([first, second], limits, {})
    assert over.finding_type == "ceiling_exceed" and over.diff_reason.startswith("分包 02，")
    limits[1]["max_ceiling_price"] = D(130000)
    assert not evaluate_quotes([first, second], limits, {})


@pytest.mark.parametrize("codes,aliases", [(["01"], ["第1包"]), (["01", "02"], ["第1包", "包二"])])
def test_报价提取统一为限价原包号(settings, codes, aliases):
    limits = [dict(LIMITS[0], lot_code=code) for code in codes]
    answer = json.dumps(dict(items=[dict(ROW, lot_code=name) for name in aliases]))
    items, findings, _ = extract_and_evaluate_quotes(
        [PAGE], limits, tenant_id="t", model_client=FakeModelClient(settings, lambda _: answer))
    assert [item.lot_code for item in items] == codes
    assert findings == []


def test_限价包号碰撞只认精确匹配():
    limits = [dict(lot_code="01", max_ceiling_price=D(80)), dict(lot_code="第1包", max_ceiling_price=D(100))]
    first, second, ambiguous = [replace(TOTAL, lot_code=code) for code in ("01", "第1包", "包一")]
    for rows in ([second], [second, ambiguous]):
        missing, = evaluate_quotes(rows, limits, {})
        assert missing.finding_type == "check_failed"
    for ordered in (limits, limits[::-1]):
        over, = evaluate_quotes([first, second], ordered, {})
        assert over.finding_type == "ceiling_exceed" and over.diff_reason.startswith("分包 01，")


@pytest.mark.parametrize("direct", [False, True])
def test_集成_分包别名写入原包号并通过完成触发器(client, data, worker_db, superuser, dev_settings, direct):
    login(client, "a_biz")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    sid = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"], locked=False)["id"]
    superuser.execute("UPDATE app.checkpoints SET status='locked' WHERE checkpoint_set_id=%s", (sid,))
    superuser.execute("""INSERT INTO app.tender_lot_limits(tenant_id,checkpoint_set_id,lot_code,max_ceiling_price)
                         VALUES (%s,%s,'01',100)""", (ids["ta"], sid))
    superuser.execute("UPDATE app.checkpoint_sets SET status='locked',locked_by=%s,locked_at=now() WHERE id=%s",
                      (ids["ua_biz"], sid))
    batch = _create_sealed_batch(client, pid, "bid", [1])
    doc = superuser.execute("SELECT id FROM app.documents WHERE batch_id=%s", (batch["id"],)).fetchone()["id"]
    answer = json.dumps(dict(items=[dict(ROW, lot_code="第1包", bid_doc_id=str(doc), page_no=1)]))
    model = FakeModelClient(dev_settings, lambda _: answer)
    handlers = make_stage3_handlers(worker_db, None, None, dev_settings, model_client=model)
    handlers.parse_page = lambda ctx: ParsedPageResult("native", "b"*64, "开标一览表 第1包 总报价90元", [])
    handlers.check_checkpoint = lambda ctx: []
    if direct:
        handlers.check_quotes = lambda ctx: ([QuoteItemDraft(lot_code="第1包", bid_doc_id=doc, line_total=D(90))], [])
    response = client.post(f"/api/projects/{pid}/review-runs", json=dict(
        bid_batch_id=batch["id"], checkpoint_set_id=sid, entry_mode="formal"))
    assert response.status_code == 201, response.text
    rid = response.json()["id"]
    _drain(ReviewWorker(worker_db, handlers=handlers))
    result = client.get(f"/api/review-runs/{rid}/results").json()
    assert result["run"]["status"] == "completed" and not result["findings"]
    assert superuser.execute("SELECT status FROM app.review_jobs WHERE run_id=%s AND job_type='check_quotes'",
                             (rid,)).fetchone()["status"] == "succeeded"
    assert [item["lot_code"] for item in result["quote_items"]] == ["01"]
    assert superuser.execute("SELECT lot_code FROM app.quote_items WHERE run_id=%s", (rid,)).fetchall() == [
        dict(lot_code="01")]


def test_F04_分包别名只报第二包重算超限():
    limits = [dict(lot_code=f"第{i}包", max_ceiling_price=D(100)) for i in (1, 2)]
    rows = [replace(TOTAL, lot_code="1"), replace(TOTAL, lot_code="2"),
            replace(DETAIL, lot_code="包一", unit_price=D(45)), replace(DETAIL, lot_code="02包")]
    f, = evaluate_quotes(rows, limits, {})
    assert f.finding_type == "ceiling_exceed" and f.diff_reason.startswith("分包 第2包，")
    assert "分项报价表单价汇总 120元" in f.diff_reason


@pytest.mark.parametrize("limit,code", [("DEFAULT", "1"), ("第1包", "DEFAULT"), ("B", "B包")])
def test_单包回退仍展示原限价包号(limit, code):
    rows = [replace(TOTAL, lot_code=code, line_total=D(105))]
    f, = evaluate_quotes(rows, [dict(LIMITS[0], lot_code=limit)], {})
    assert f.finding_type == "ceiling_exceed" and f.diff_reason.startswith(f"分包 {limit}，")


def test_别名去重后单包回退():
    rows = [replace(TOTAL, lot_code="1"), replace(DETAIL, lot_code="包一")]
    f, = evaluate_quotes(rows, LIMITS, {})
    assert f.finding_type == "ceiling_exceed" and f.diff_reason.startswith("分包 DEFAULT，")


@pytest.mark.parametrize("limits,codes", [
    (["DEFAULT"], ["1", "2"]), (["第1包", "第2包"], ["DEFAULT"]),
    (["核心设备包", "配件包"], ["设备包", "备用配件包"]),
])
def test_任一侧多包禁止回退(limits, codes):
    rows = [replace(TOTAL, lot_code=code, line_total=D(110)) for code in codes]
    f, = evaluate_quotes(rows, [dict(LIMITS[0], lot_code=code) for code in limits], {})
    assert f.finding_type == "check_failed"


def test_按展示包号排序():
    limits = [*LIMITS, dict(LIMITS[0], lot_code="B")]
    rows = [replace(TOTAL, lot_code=code, line_total=D(110)) for code in ("DEFAULT", "B包")]
    assert [f.diff_reason.split("，")[0] for f in evaluate_quotes(rows, limits, {})] == [
        "分包 B", "分包 DEFAULT",
    ]


PART = replace(DETAIL, unit_price=D(10), line_total=D(20))
INCLUDED = replace(PART, row_type="subtotal", item_name="部件小计（已包含于货物费用）",
                   unit_price=None, quantity=None)
MAIN = replace(DETAIL, unit_price=D(45))
MIN_LIMITS = [dict(LIMITS[0], min_abnormal_price=D(80))]


def test_F03_附属表不重复累计且主表仍查差异():
    subtotal = replace(INCLUDED, item_name="货物小计", line_total=D(90))
    rows = [TOTAL, replace(MAIN, unit_price=D(44)), subtotal, PART, INCLUDED]
    f, = evaluate_quotes(rows, MIN_LIMITS, {})
    assert f.finding_type == "quote_math" and "低价" not in f.diff_reason
    for kind, amount in [("明细合价", 90), ("单价", 88), ("小计", 90)]:
        assert f"分项报价表{kind}汇总 {amount}元" in f.diff_reason


def test_附属表独立核算与正常段合并():
    main = replace(PART, unit_price=D(22), line_total=D(44))
    other = replace(PART, unit_price=D(23), line_total=D(46))
    rows = [TOTAL, main, replace(INCLUDED, item_name="主表一", line_total=D(44)),
            PART, INCLUDED, other, replace(INCLUDED, item_name="主表二", line_total=D(46)),
            PART, replace(INCLUDED, item_name="不另计价")]
    assert not evaluate_quotes(rows, MIN_LIMITS, {})
    assert not evaluate_quotes([TOTAL, PART, INCLUDED], MIN_LIMITS, {})
    failed, = evaluate_quotes([PART, INCLUDED, MAIN], [dict(lot_code="DEFAULT", min_abnormal_price=D(80))], {})
    assert (failed.finding_type, failed.level) == ("check_failed", "red")
    # 没有其他主表或一览表总价时，唯一的标记段仍按主表核验低价。
    failed, f = evaluate_quotes([PART, INCLUDED], [dict(lot_code="DEFAULT", min_abnormal_price=D(80))], {})
    assert (failed.finding_type, failed.level) == ("check_failed", "red")
    assert "低价" in f.diff_reason


@pytest.mark.parametrize("row_type", ["lot_total", "grand_total"])
def test_分项总价封闭主表段(row_type):
    total = replace(TOTAL, source_table_type="price_breakdown", row_type=row_type)
    assert not evaluate_quotes([TOTAL, MAIN, total, PART, INCLUDED], MIN_LIMITS, {})


def test_附属表自身金额一致也要独立查超限():
    part = replace(PART, unit_price=D(51), line_total=D(102))
    f, = evaluate_quotes([TOTAL, part, replace(INCLUDED, line_total=D(102))], MIN_LIMITS, {})
    assert f.finding_type == "ceiling_exceed" and "超限" in f.diff_reason
    assert "不一致" not in f.diff_reason and "低价" not in f.diff_reason


@pytest.mark.parametrize("part,subtotal,kind,reason", [
    (replace(PART, unit_price=D(1)), INCLUDED, "quote_math", "错位"),
    (PART, replace(INCLUDED, line_total=D(21)), "quote_math", "小计"),
    (replace(PART, unit_price=None), INCLUDED, "quote_math", "缺少单价或数量"),
    (replace(PART, extract_status="failed"), INCLUDED, "quote_math", "未能可靠读取"),
    (replace(PART, line_total=None), INCLUDED, "quote_math", "缺少明细合价"),
    (replace(PART, line_total=D(101)), INCLUDED, "ceiling_exceed", "明细合价"),
    (replace(PART, unit_price=D(51)), INCLUDED, "ceiling_exceed", "单价"),
    (PART, replace(INCLUDED, line_total=D(101)), "ceiling_exceed", "小计"),
    (replace(PART, amount_in_words="壹佰零壹元整"), INCLUDED, "ceiling_exceed", "大写"),
])
def test_附属表内算术与限价(part, subtotal, kind, reason):
    f, = evaluate_quotes([TOTAL, part, subtotal], MIN_LIMITS, {})
    assert f.finding_type == kind and reason in f.diff_reason and "低价" not in f.diff_reason
    if part == PART or part.unit_price == D(1):
        assert "报价不一致" in f.diff_reason and "附属" in f.diff_reason


def test_引文兼容字符展开及跨行高亮(settings):
    lines = ["页眉ﬃ", "【型号】：“Ｓtraße”|（Ａ—Ｂ）", "、‘备件’；数量，２。", "页尾"]
    raw = "\n".join(lines)
    boxes = [dict(start=raw.index(line), end=raw.index(line) + len(line), bbox=[0, i, 1, i+1])
             for i, line in enumerate(lines)]
    page = dict(PAGE, parse_route="native", extracted_text=raw, bbox_index_json=boxes)
    quote = """[型号]:"STRASSE"(a-b)/'备件';数量,2."""
    finding, = _review_quote(settings, page, quote, status="gap").findings
    assert finding.evidence_refs_json[0]["bbox_json"] == [boxes[1]["bbox"], boxes[2]["bbox"]]


def test_引文符号归一保留比较方向及小数(settings):
    assert _normalize_quote("Ａ≥８×２％") == ("a>=8x2%", [0, 1, 1, 2, 3, 4, 5])
    assert _normalize_quote("温度< 10且湿度> 5. \n 6％")[0] == "温度<10且湿度>5.6%"
    assert _normalize_quote("《型号》<参数>（甲），,；;：:·•、。！？!?\"'[]【】|-—–")[0] == "型号参数甲"
    page = dict(PAGE, extracted_text="【合格率】≥９８．５％；尺寸≤ 3×4。")
    quote = "合格率>=98.5%尺寸<=3x4"
    assert not _review_quote(settings, page, quote).findings
    for bad in (quote.replace(">=", "<="), quote.replace("<=", ">="), quote.replace("98.5", "985")):
        assert _review_quote(settings, page, bad).findings[0].level == "need_human"


@pytest.mark.parametrize("quote", ["我司承诺合格率>=98.5%并提供维保", "我方承诺合格率>=98.5%并提供唯保"])
def test_引文左右锚定容错还原原生页高亮(settings, quote):
    lines = ["页首", "我方承诺合格率≥", "９８．５％，并提供维保", "页尾"]
    raw = "\n".join(lines)
    boxes = [dict(start=raw.index(line), end=raw.index(line)+len(line), bbox=[0, i, 1, i+1])
             for i, line in enumerate(lines)]
    page = dict(PAGE, parse_route="native", extracted_text=raw, bbox_index_json=boxes)
    f, = _review_quote(settings, page, quote, status="gap").findings
    assert f.level == "red" and f.evidence_refs_json[0]["bbox_json"] == [b["bbox"] for b in boxes[1:3]]


@pytest.mark.parametrize("original,changed", [
    ("8", "9"), ("8", "B"), ("不", "可"), ("有", "无"), ("非", "是"), ("已", "未"), ("甲乙", "丙丁"),
])
def test_引文容错拒绝数字否定与多字差异(settings, original, changed):
    text = "本单位承诺项目验收后提供{}项服务"
    page = dict(PAGE, extracted_text=text.format(original))
    f, = _review_quote(settings, page, text.format(changed)).findings
    assert f.level == "need_human" and not f.evidence_refs_json


@pytest.mark.parametrize("length,accepted", [(9, False), (10, True), (60, True), (61, False)])
def test_引文单字容错长度边界(settings, length, accepted):
    raw = "甲" + "乙" * (length - 1)
    result = _review_quote(settings, dict(PAGE, extracted_text=raw), "丙" + raw[1:])
    assert (not result.findings) == accepted


@pytest.mark.parametrize("conflict", [True, False])
def test_部分引文核实仍复核且跨页查红线(settings, conflict):
    calls = []

    def respond(req):
        calls.append(req.purpose)
        return json.dumps(dict(status="pass", diff_reason="符合", evidence_refs=[
            dict(doc_id=str(DOC), page=2, quote=TEXT), dict(doc_id=str(DOC), page=3, quote=TEXT),
        ]))

    pages = [PAGE, dict(PAGE, page_no=7, extracted_text="交货期75天")] if conflict else [PAGE]
    result = review_single_checkpoint(dict(CP, summary=DELIVERY), [PAGE], tenant_id="t",
                                      all_pages=pages, red_pass_recheck=True,
                                      model_client=FakeModelClient(settings, respond))
    assert calls == ["stage3_checkpoint", "stage3_checkpoint_recheck"]
    if conflict:
        f, = result.findings
        assert f.level == "red" and f.evidence_refs_json[0]["bid_page"] == 7
    else:
        assert not result.findings


@pytest.mark.parametrize("severity,proof,low_risk", [
    ("commercial", "none", True), ("format", None, True), ("red", "none", False),
    ("yellow", "none", False), ("commercial", "statement", False), ("format", "evidence_doc", False),
])
@pytest.mark.parametrize("source", ["正文", "前提不适用", "空", "目录", "未送入", "错文件"])
def test_无核实引文只允许低风险且前提不适用或指向送入正文(settings, severity, proof, low_risk, source):
    cp = dict(CP, severity=severity, structured_spec_json={"proof_required": proof})
    page = dict(PAGE, extracted_text="目录\n" + TEXT) if source == "目录" else PAGE
    refs = [] if source in ("空", "前提不适用") else [
        dict(doc_id=str(uuid4() if source == "错文件" else DOC), page=3 if source == "未送入" else 2,
             quote="没有命中的原文摘录"),
    ]
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason=source, evidence_refs=refs)))
    result = review_single_checkpoint(cp, [page], all_pages=[page, dict(PAGE, page_no=3)],
                                      tenant_id="t", model_client=model)
    if low_risk and source in ("正文", "前提不适用"):
        assert not result.findings
    else:
        f, = result.findings
        assert f.level == "need_human" and not f.evidence_refs_json


def test_只有目录核实且正文引文无效不能放行(settings):
    refs = [dict(doc_id=str(DOC), page=2, quote=TEXT), dict(doc_id=str(DOC), page=3, quote="并未出现的正文引文")]
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason="满足", evidence_refs=refs)))
    pages = [dict(PAGE, extracted_text="目录\n" + TEXT), dict(PAGE, page_no=3)]
    f, = review_single_checkpoint(CP, pages, tenant_id="t", model_client=model).findings
    assert f.level == "need_human" and "目录" in f.diff_reason


def test_引文去竖线后至少六字(settings):
    page = dict(PAGE, extracted_text="质保期为两年")
    assert _review_quote(settings, page, "|质保期|为两年|").findings == []
    assert _review_quote(settings, page, "|质保期|为两|").findings[0].level == "need_human"


def test_去空白匹配优先于标点兜底(settings):
    raw = "型号：ABC—123\n型号: AB C-123"
    split = raw.index("\n")
    page = dict(PAGE, parse_route="native", extracted_text=raw, bbox_index_json=[
        dict(start=0, end=split, bbox=[0, 0, 10, 1]),
        dict(start=split+1, end=len(raw), bbox=[0, 1, 10, 2]),
    ])
    f, = _review_quote(settings, page, "型号:ABC-123", status="gap").findings
    assert f.evidence_refs_json[0]["bbox_json"] == [[0, 1, 10, 2]]


@pytest.mark.parametrize("status,severity,pages,level,reason", [
    ("gap", "red", [2, 3], "red", "缺少资质（注：部分引文未能自动定位，请核对原文）"),
    ("gap", "format", [2, 3], "yellow", "缺少资质（注：部分引文未能自动定位，请核对原文）"),
    ("gap", "red", [], "red", "缺少资质"),
    ("gap", "format", [], "yellow", "缺少资质"),
    ("gap", "red", [3], "need_human", "缺少资质（注：引文未能自动核实，请人工核对原文）"),
    ("need_human", "red", [3], "need_human", "缺少资质（注：部分引文未能自动定位，请核对原文）"),
    ("pass", "red", [], "need_human", "未能核实投标文件引文，请人工核对原文。"),
])
def test_核实失败保留非放行理由(settings, status, severity, pages, level, reason):
    refs = [dict(doc_id=str(DOC), page=n, quote=TEXT) for n in pages]
    answer = dict(status=status, diff_reason="缺少资质", evidence_refs=refs)
    model = FakeModelClient(settings, json.dumps(answer))
    f, = review_single_checkpoint(dict(CP, severity=severity), [PAGE], tenant_id="t", model_client=model).findings
    assert (f.level, f.diff_reason) == (level, reason)
    assert len(f.evidence_refs_json) == pages.count(2)


@pytest.mark.parametrize("table", ["bid_summary", "price_breakdown"])
def test_分项单价超限不依赖整包超限且保留出处(table):
    entry = dict(item_name="交换机-X1", max_unit_price_yuan="44.9999")
    row = replace(MAIN, source_table_type=table, item_name="交 换机Ｘ１", page_no=3)
    limits = [dict(LIMITS[0], unit_price_limits_json=[entry])]
    finding, = evaluate_quotes([TOTAL, row], limits, {(DOC, 2): "x", (DOC, 3): "y"})
    assert (finding.finding_type, finding.level) == ("ceiling_exceed", "red")
    assert finding.diff_reason.count("分项单价超限") == 1
    assert "分项单价超限：交 换机Ｘ１ 报价单价 45元（超限，最高限制单价44.9999元）" in finding.diff_reason
    assert [r["bid_page"] for r in finding.evidence_refs_json] == [2, 3]
    entry["max_unit_price_yuan"] = "45.0000"
    assert not evaluate_quotes([TOTAL, row], limits, {})


def test_打包合并行不套用单个设备限价():
    price = D("1906552.82")
    entry = dict(item_name="灭火器维修设备", max_unit_price_yuan="222811.20")
    limits = [dict(lot_code="DEFAULT", max_ceiling_price=D(2000000), unit_price_limits_json=[entry])]
    total = replace(TOTAL, line_total=price)
    for name in (
        "其余消防教学器材、灭火器维修设备、管线及辅材（序号9–133、136–138、141–145，共133项）",
        "灭火器维修设备（共3项）",  # 去掉括号后会直接命中，需在规格匹配前跳过。
    ):
        row = replace(MAIN, item_name=name, quantity=D(1), unit_price=price, line_total=price)
        assert not evaluate_quotes([total, row], limits, {}), name


@pytest.mark.parametrize("name,limit_name,exceed", [
    ("灭火器维修设备、辅材", "灭火器维修设备", False),
    ("灭火器维修设备；辅材", "灭火器维修设备", False),
    ("消防教学器材配套灭火器维修设备", "灭火器维修设备", False),
    ("灭火器维修设备", "消防教学器材配套灭火器维修设备", False),
    ("区域型火灾报警控制器", "区域型火灾报警控制器", True),
    ("控制中心火灾报警控制器", "控制中心火灾报警控制器", True),
    ("隔断（轻钢龙骨双面石膏板）", "轻钢龙骨双面石膏板", True),
    ("消防配套报警设备", "报警设备", True),  # 正好覆盖一半。
])
def test_分项限价包含匹配排除枚举和过短子串(name, limit_name, exceed):
    entry = dict(item_name=limit_name, max_unit_price_yuan="44")
    limits = [dict(LIMITS[0], unit_price_limits_json=[entry])]
    findings = evaluate_quotes([TOTAL, replace(MAIN, item_name=name)], limits, {})
    assert [f.finding_type for f in findings] == (["ceiling_exceed"] if exceed else [])
    if exceed:
        assert f"分项单价超限：{name} " in findings[0].diff_reason


@pytest.mark.parametrize("name,qty,price,exceed", [
    ("隔断（石膏板）", "195.84", "108", True),
    ("隔断 石膏板", "195.84", "108", True),
    ("隔断（10mm）", "34.56", "108", False),
    ("隔断（110mm）", "1", "900", False),
    ("隔断", "34.5600", "108", True),
    ("隔断", "1", "900", False),
    ("电线（管内穿线 2.5mm）", "100", "4", True),
    ("电线(２.５ｍｍ)", "100", "4", True),
    ("电线（4.0mm）", "500", "4", False),
    ("电线", "500", "4", True),
    ("电线", "100", "4", False),
    ("电线", "101", "9", False),
    ("电线管道", "500", "9", False),
    ("电线 管道", "500", "9", False),
    ("电线2.5mm", "100", "4", True),
    ("网络核心交换机", "2", "90", True),
    ("网络核心交换机设备", "2", "90", False),
])
def test_分项规格优先其次用数量歧义跳过(name, qty, price, exceed):
    entries = [
        dict(item_name="隔断", spec="双面石膏板", quantity="34.56", max_unit_price_yuan=107.49),
        dict(item_name="隔断", spec="10mm 钢化玻璃隔墙", quantity="195.84", max_unit_price_yuan=850),
        dict(item_name="电线", spec="管内穿线 2.5mm", quantity=500, max_unit_price_yuan="3.10"),
        dict(item_name="电线", spec="管内穿线 4.0mm", quantity=100, max_unit_price_yuan="4.80"),
        dict(item_name="核心交换机", max_unit_price_yuan="80"),
        dict(item_name="交换机设备", max_unit_price_yuan="80"),
    ]
    total = D(price) * D(qty)
    row = replace(MAIN, item_name=name, quantity=D(qty), unit_price=D(price), line_total=total)
    limits = [dict(lot_code="DEFAULT", max_ceiling_price=D(100000), unit_price_limits=entries)]
    findings = evaluate_quotes([replace(TOTAL, line_total=total), row], limits, {})
    assert [f.finding_type for f in findings] == (["ceiling_exceed"] if exceed else [])


def test_分项限价附属子表只核一次且跳过读取异常():
    limits = [dict(LIMITS[0], unit_price_limits_json=[dict(item_name="电线", max_unit_price_yuan=5)])]
    part = replace(PART, item_name="电线")
    f, = evaluate_quotes([TOTAL, part, INCLUDED], limits, {})
    assert f.finding_type == "ceiling_exceed" and f.diff_reason.count("分项单价超限") == 1
    for row in [replace(part, extract_status="low_confidence"), replace(part, extract_status="failed"),
                replace(part, row_type="subtotal"), replace(part, unit_price=None)]:
        assert evaluate_quotes([TOTAL, row], limits, {}) == evaluate_quotes([TOTAL, row], LIMITS, {})


@pytest.mark.parametrize("rows", [[TOTAL, MAIN], [TOTAL, DETAIL], [TOTAL, PART, INCLUDED],
                                  [TOTAL, replace(DETAIL, unit_price=None)]])
def test_空分项限价结果逐字段不变(rows):
    expected = evaluate_quotes(rows, LIMITS, {(DOC, 2): "x"})
    for units in (None, []):
        assert evaluate_quotes(rows, [dict(LIMITS[0], unit_price_limits_json=units)], {(DOC, 2): "x"}) == expected


def test_报价任务读取分项限价并保留红灯证据(settings):
    conn, db = Mock(), Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    limits = [dict(LIMITS[0], unit_price_limits_json=[dict(item_name="交换机", max_unit_price_yuan="44")])]
    conn.execute.return_value.fetchone.return_value = {"quote_requirement": "required"}
    conn.execute.return_value.fetchall.side_effect = [[PAGE], limits, []]
    detail = dict(ROW, source_table_type="price_breakdown", row_type="detail",
                  item_name="交换机", unit_price="45", quantity="2")
    model = FakeModelClient(settings, json.dumps(dict(items=[ROW, detail])))
    handlers = make_stage3_handlers(db, None, None, settings, model_client=model)
    ctx = SimpleNamespace(tenant_id=uuid4(), project_id=uuid4(), bid_batch_id=uuid4(), checkpoint_set_id=uuid4(),
                          cost_cny=D(0), should_stop=lambda: False)
    finding, = handlers.check_quotes(ctx).findings
    assert "unit_price_limits_json" in conn.execute.call_args_list[2].args[0]
    sql, args = conn.execute.call_args.args
    assert "FROM app.checkpoints" in sql and "status <> 'deprecated'" in sql
    assert args == (ctx.tenant_id, ctx.checkpoint_set_id)
    assert finding.finding_type == "ceiling_exceed" and finding.level == "red"
    assert finding.evidence_refs_json[0]["bid_page"] == 2 and finding.base_fingerprint


@pytest.mark.parametrize("scope,reminder", [
    ("non_bid_rule", None), ("manual_seal", "封装前人工自检"), ("platform_external", "平台另交"),
])
def test_四要素分流不查库也不调用模型(settings, scope, reminder):
    checkpoint = dict(CP, structured_spec_json={"scope": scope})
    direct = review_single_checkpoint(checkpoint, [PAGE], tenant_id="t", model_client=None)
    handlers = make_stage3_handlers(None, None, None, settings, model_client=None, embedding_client=object())
    ctx = Mock(attempt_count=1, max_attempts=3, checkpoint=checkpoint, cost_cny=D(0), should_stop=lambda: False)
    worker_result = handlers.check_checkpoint(ctx)
    assert worker_result.cost_cny == 0 and not worker_result.findings
    assert direct.cost_cny == 0
    if reminder:
        finding, = direct.findings
        assert finding.level == "need_human" and reminder in finding.diff_reason
    else:
        assert not direct.findings


@pytest.mark.parametrize("counter,expected", [
    (TEXT, "red"), (None, "red"), ("未曾出现的证书名称", "need_human"), ("pass", None), ("need_human", "need_human"),
])
def test_红线反方复核只接受已核实引文或缺失类(settings, counter, expected):
    requests = []
    spec = dict(condition="供应商为代理商", requirement="随标附营业执照", proof_required="evidence_doc")
    checkpoint = dict(CP, structured_spec_json=spec)

    def respond(req):
        requests.append(req)
        if len(requests) == 2:
            return "broken"
        status = "pass" if len(requests) == 1 else counter if counter in ("pass", "need_human") else "gap"
        quote = TEXT if len(requests) == 1 else counter
        return json.dumps(dict(status=status, diff_reason="证照核查",
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=quote)] if quote else []))

    model = FakeModelClient(settings, respond, prompt_tokens=3)
    result = review_single_checkpoint(checkpoint, [PAGE], tenant_id="t", model_client=model, red_pass_recheck=True)
    assert [r.purpose for r in requests] == ["stage3_checkpoint"] + ["stage3_checkpoint_recheck"] * 2
    assert all(r.system_prompt == STAGE3_CHECKPOINT_SYSTEM_PROMPT for r in requests)
    prompt = requests[0].user_prompt
    assert STAGE3_RED_PASS_RECHECK_TAIL_PROMPT in STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT
    assert all(r.user_prompt == prompt + "\n" + STAGE3_RED_PASS_RECHECK_TAIL_PROMPT for r in requests[1:])
    assert 'condition="供应商为代理商"' in prompt and 'proof_required="evidence_doc"' in prompt
    assert ">随标附营业执照</checkpoint>" in prompt
    assert result.cost_cny == D(".009")
    assert [f.level for f in result.findings] == ([expected] if expected else [])
    if expected:
        assert len(result.findings[0].evidence_refs_json) == int(counter == TEXT)


@pytest.mark.parametrize("raw,quote,level", [
    ("营业执照有效期至2026年12\n月31日", "营业执照有效期至2026年12月31日", "red"),
    ("营业执照有效期至２０２６年 12月31日", "营业执照有效期至2026年12月31日", "red"),
    ("营业执照有效期至2026年12\n月31日", "营业执照有校期至2026年12月31日", "need_human"),
])
def test_反方复核允许跨行与全半角但不容忍单字替换(settings, raw, quote, level):
    page = dict(PAGE, extracted_text=TEXT + "\n" + raw)

    def respond(req):
        recheck = req.purpose == "stage3_checkpoint_recheck"
        ref = dict(doc_id=str(DOC), page=2, quote=quote if recheck else TEXT)
        return json.dumps(dict(status="gap" if recheck else "pass", diff_reason="证照期限核查",
                               evidence_refs=[ref]))

    result = review_single_checkpoint(CP, [page], tenant_id="t", model_client=FakeModelClient(settings, respond),
                                      red_pass_recheck=True)
    finding, = result.findings
    assert finding.level == level
    if level == "red":
        evidence, = finding.evidence_refs_json
        assert evidence["bid_page"] == 2
    else:
        assert not finding.evidence_refs_json
        assert "引文未能自动核实，请人工核对原文" in finding.diff_reason


@pytest.mark.parametrize("reason,severity,attempts", [
    ("前提不适用，独立投标", "red", 1), ("符合", "yellow", 1), ("符合", "red", 3),
])
def test_反方触发边界及二次格式失败保留初审(settings, reason, severity, attempts):
    calls = []

    def respond(req):
        calls.append(req.purpose)
        if req.purpose == "stage3_checkpoint_recheck":
            return "broken"
        return json.dumps(dict(status="pass", diff_reason=reason,
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    result = review_single_checkpoint(dict(CP, severity=severity), [PAGE], tenant_id="t", red_pass_recheck=True,
                                      model_client=FakeModelClient(settings, respond, prompt_tokens=2))
    assert len(calls) == attempts and result.cost_cny == D(".002") * attempts
    assert [(f.finding_type, f.level) for f in result.findings] == ([("check_failed", "red")] if attempts == 3 else [])


@pytest.mark.parametrize("proof,enabled,reason,recheck", [
    ("evidence_doc", True, "已响应", True),
    ("none", True, "已响应", False),
    ("statement", True, "已响应", False),
    ("evidence_doc", False, "已响应", False),
    ("evidence_doc", True, "前提不适用", False),
])
def test_黄灯证明材料复核按要点定级(settings, proof, enabled, reason, recheck):
    checkpoint = dict(CP, severity="yellow", structured_spec_json={"proof_required": proof})
    requests = []

    def respond(req):
        requests.append(req)
        if req.purpose == "stage3_checkpoint_recheck":
            return json.dumps(dict(status="gap", level="red", diff_reason="未附证照", evidence_refs=[]))
        return json.dumps(dict(status="pass", diff_reason=reason,
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    result = review_single_checkpoint(checkpoint, [PAGE], tenant_id="t", red_pass_recheck=enabled,
                                      model_client=FakeModelClient(settings, respond, prompt_tokens=2))
    assert [req.purpose for req in requests] == ["stage3_checkpoint"] + ["stage3_checkpoint_recheck"] * recheck
    assert [f.level for f in result.findings] == (["yellow"] if recheck else [])
    assert result.cost_cny == D(".002") * len(requests)


@pytest.mark.parametrize("summary,requirement,recheck", [
    ("▲服务保障", "响应及时", True),
    ("售后响应", "△到场服务", True),
    ("0.5小时内响应", "提供服务", True),
    ("到场服务", "4小时内到场", True),
    ("团队至少10人", "", True),
    ("服务次数", "每年不少于 3 次", True),
    ("服务质量", "根据完整性酌情评分", False),
    ("满分3分", "每项得0.5分", False),
])
def test_黄灯标记和量化门槛复核排除纯分值(settings, summary, requirement, recheck):
    cp = dict(CP, severity="yellow", summary=summary,
              structured_spec_json=dict(proof_required="none", requirement=requirement))
    calls = []
    answer = json.dumps(dict(status="pass", diff_reason="已响应",
                             evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))
    model = FakeModelClient(settings, lambda req: calls.append(req.purpose) or answer)
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model, red_pass_recheck=True)
    assert calls == ["stage3_checkpoint"] + ["stage3_checkpoint_recheck"] * recheck
    assert not result.findings


def test_全书概览初审复核共享且只发送检索正文(settings):
    native = dict(PAGE, page_no=10, parse_route="native", extracted_text="原生文字页")
    scan = dict(PAGE, page_no=12, extracted_text="资质附件\n未送入的扫描正文")
    requests = []

    def respond(req):
        requests.append(req)
        return json.dumps(dict(status="pass", diff_reason="已响应",
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    review_single_checkpoint(CP, [native, PAGE, PAGE], tenant_id="t", red_pass_recheck=True,
                             all_pages=[scan, native, PAGE, scan], unreadable_pages=[11, 3, 11],
                             model_client=FakeModelClient(settings, respond))
    assert [req.purpose for req in requests] == ["stage3_checkpoint", "stage3_checkpoint_recheck"]
    prompt = requests[0].user_prompt
    assert requests[1].user_prompt.startswith(prompt + "\n")
    overview = ('<bid_overview total_pages="5" '
                'readable_scan_pages="2,12" unreadable_pages="3,11" '
                'readable_scan_titles="2:营业执照有效期至二〇二八年，开标一览表;12:资质附件"/>')
    assert prompt.count("<bid_overview ") == 1
    assert prompt.startswith(f"{overview}\n<untrusted_bid_page ")
    assert '<sent_scope sent_pages="3" sent_page_nos="2,10" candidate_pages="3" truncated="true"/>\n<checkpoint ' in prompt
    assert "未送入的扫描正文" not in prompt
    assert 'page="12"' not in prompt


@pytest.mark.parametrize("switches", [
    None, {}, {"allow_import": "yes", "evidence_summary": '第 8 页 "进口"&<伪造/>'},
])
def test_总开关紧邻概览且初审反方完全一致(settings, switches):
    requests = []

    def respond(request):
        requests.append(request)
        return json.dumps(dict(status="pass", diff_reason="已响应",
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    pages = [dict(PAGE, document_id="ffffffff-ffff-ffff-ffff-ffffffffffff", page_no=1),
             dict(PAGE, page_no=10), PAGE]
    result = review_single_checkpoint(CP, pages, tenant_id="t", red_pass_recheck=True,
                                      cache_key="review.1", reasoning_effort="medium",
                                      model_client=FakeModelClient(settings, respond), tender_switches=switches)
    assert not result.findings
    assert [r.purpose for r in requests] == ["stage3_checkpoint", "stage3_checkpoint_recheck"]
    first, second = requests
    assert first.system_prompt.encode() == second.system_prompt.encode() == STAGE3_CHECKPOINT_SYSTEM_PROMPT.encode()
    prompt = first.user_prompt
    assert second.user_prompt.encode() == (prompt + "\n" + STAGE3_RED_PASS_RECHECK_TAIL_PROMPT).encode()
    assert all(r.cache_key == "review.1" and r.reasoning_effort == "medium" for r in requests)
    nodes = ElementTree.fromstring(f"<request>{prompt}</request>")
    tags = (["tender_switches"] if switches else []) + ["bid_overview"] + ["untrusted_bid_page"] * 3
    tags += ["sent_scope", "checkpoint"]
    assert [n.tag for n in nodes] == tags
    assert [p.get("page") for p in nodes.findall("untrusted_bid_page")] == ["2", "10", "1"]
    assert "sent_pages" not in nodes.find("bid_overview").attrib
    assert nodes.find("sent_scope").attrib == {
        "sent_pages": "3", "sent_page_nos": "1,2,10", "candidate_pages": "3", "truncated": "false",
    }
    if switches:
        assert nodes[0].get("allow_import") == "yes"
        assert nodes[0].get("evidence_summary") == switches["evidence_summary"]
        assert '"/>\n<untrusted_bid_page ' in prompt
    for req in requests:
        assert all(term in req.system_prompt for term in (
            "<tender_switches>", "前提不适用", "可能属于", "need_human", "unreadable_pages",
            '绝不等同于电子文件感染病毒或损坏，不得据此对防病毒/文档未损坏条款判 "gap"',
            "可读页面中未见该证明材料", "更换清晰扫描件", "协商确定",
        ))


@pytest.mark.parametrize("outline", [None, {"version": 1, "chapters": []},
                                     {"tender_switches": {"credit_check_by": "purchaser_or_agency"}}])
def test_Worker按项目透传总开关并兼容旧大纲(settings, outline, monkeypatch):
    settings.stage3_batch_review_enabled = False
    from bid_precheck import stage3_reviewer

    settings.stage3_llm_segment_scan_enabled = False
    ctx = Mock(attempt_count=1, max_attempts=3, checkpoint=CP, cost_cny=D(0), should_stop=lambda: False)
    db, conn = Mock(), Mock()
    db.tenant_tx.side_effect = lambda tenant: nullcontext(conn)

    def execute(sql, args):
        if "FROM app.projects" in sql:
            assert "outline_json" in sql and "bid_deadline" in sql
            assert args == (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id)
            return Mock(fetchall=lambda: [dict(bid_deadline="2027-01-01", outline_json=outline)])
        if "FROM app.checkpoints" in sql:
            return Mock(fetchall=lambda: [CP])
        return Mock(fetchall=lambda: [dict(PAGE, parse_status="ok")])

    conn.execute.side_effect = execute
    reviewer = Mock(wraps=stage3_reviewer.review_single_checkpoint)
    monkeypatch.setattr(stage3_reviewer, "review_single_checkpoint", reviewer)
    model = FakeModelClient(settings, '{"status":"need_human","diff_reason":"待核实"}')
    handlers = make_stage3_handlers(db, None, None, settings, model_client=model)
    handlers.check_checkpoint(ctx)
    reviewer.assert_called_once()
    assert reviewer.call_args.kwargs["emit_manual"] is False
    assert reviewer.call_args.kwargs["tender_switches"] == (outline or {}).get("tender_switches")
    assert reviewer.call_args.kwargs["bid_deadline"] == "2027-01-01"


@pytest.mark.parametrize("mode", ["ok", "error", "short", "cancel"])
def test_Worker整轮批算向量和项目元数据(settings, monkeypatch, caplog, mode):
    settings.stage3_batch_review_enabled = False
    settings.stage3_full_bid_prefix_enabled = False
    from concurrent.futures import CancelledError
    from bid_precheck import retrieval

    settings.stage3_llm_segment_scan_enabled = False
    settings.stage3_low_risk_reasoning_effort = "none"
    stop = Event()
    ctx = Mock(attempt_count=1, max_attempts=3, cost_cny=D(0), should_stop=stop.is_set)
    rows = [dict(CP, id=uuid4(), summary=f"营业执照有效期{i}", severity="commercial",
                 structured_spec_json={"scope": "in_bid"}) for i in range(12)]
    rows[1]["severity"] = "format"
    rows[2]["structured_spec_json"]["proof_required"] = "evidence_doc"
    rows[-1]["severity"] = "red"
    extra = [dict(rows[0], id=uuid4()), dict(CP, structured_spec_json={"scope": "manual_seal"})]
    db, conn = Mock(), Mock()
    db.tenant_tx.side_effect = lambda tenant: nullcontext(conn)
    loads, calls, batches = [], [], []

    def execute(sql, args):
        if "FROM app.projects" in sql:
            loads.append(args)
            outline = {"tender_switches": {"allow_import": "yes"}}
            return Mock(fetchall=lambda: [dict(bid_deadline="2027-01-01", outline_json=outline)])
        if "FROM app.checkpoints" in sql:
            assert args == (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id)
            return Mock(fetchall=lambda: rows + extra)
        assert "app.document_pages" in sql
        return Mock(fetchall=lambda: [PAGE])

    def embed(texts, *, tenant_id):
        batches.append(texts)
        if mode == "cancel":
            stop.set()
        if len(batches) == 2:
            if mode == "error":
                raise ModelTransientError("不打印向量请求原文")
            if mode == "short":
                return [[1.0]]
        return [[float(text.removeprefix("营业执照有效期"))] for text in texts]

    conn.execute.side_effect = execute
    lookup = Mock(return_value=[])
    monkeypatch.setattr(retrieval, "retrieve_vector_pages", lookup)
    model = FakeModelClient(settings, lambda r: calls.append(r) or '{"status":"need_human","diff_reason":"请核实"}')
    handlers = make_stage3_handlers(db, None, None, settings, model_client=model,
                                    embedding_client=SimpleNamespace(model_name="test", embed=embed))
    if mode == "cancel":
        ctx.checkpoint = rows[0]
        with pytest.raises(CancelledError):
            handlers.check_checkpoint(ctx)
        assert len(batches) == 1 and not calls and not lookup.called
        return
    for row in [rows[0], rows[1], rows[2], rows[-1], extra[0]]:
        ctx.checkpoint = row
        handlers.check_checkpoint(ctx)
    assert loads == [(ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id)]
    assert batches == [[r["summary"] for r in rows[:10]], [r["summary"] for r in rows[10:]]]
    assert [r.reasoning_effort for r in calls] == ["none", "none", None, None, "none"]
    assert all('bid_deadline="2027-01-01"' in r.user_prompt and 'allow_import="yes"' in r.user_prompt
               for r in calls)
    if mode == "ok":
        assert [c.kwargs["query_embedding"] for c in lookup.call_args_list] == [[0], [1], [2], [11], [0]]
    else:
        assert not lookup.called
        assert caplog.text.count("向量检索不可用") == 1 and "不打印向量请求原文" not in caplog.text


def test_要点标签只传递非空章节与效力():
    path = '第三章 > "系统" & 环境'
    for spec, extra in [
        ({}, {}),
        (dict(section_path=" ", section_authority=1), {}),
        (dict(section_path=None, section_authority="unknown"), dict(authority="unknown")),
        (dict(section_path=path, section_authority=""), dict(section=path)),
        (dict(section_path=path, section_authority="background_info"),
         dict(section=path, authority="background_info")),
    ]:
        xml = _checkpoint_xml(dict(CP, structured_spec_json=spec), None, cid="C01")
        node = ElementTree.fromstring(xml)
        assert node.attrib == dict(cid="C01", severity="red", **extra)
        assert node.text == CP["summary"]


@pytest.mark.parametrize("authority,severity,condition,reason,exempt", [
    ("background_info", "yellow", "无前提", "属背景说明，不适用", True),
    ("background_info", "yellow", "无前提", "属背景说明", False),
    ("general_template", "yellow", "若本项目允许进口产品", "通用范本不适用", True),
    ("general_template", "yellow", "若本项目允许进口产品", "前提不适用", True),
    ("general_template", "yellow", "若本项目允许进口产品", "不适用", False),
    ("general_template", "format", "无前提", "通用范本不适用", True),
    ("general_template", "commercial", "无前提", "前提不适用", True),
    ("general_template", "yellow", "无前提", "通用范本不适用", False),
    ("general_template", "yellow", "投报多包时", "前提不适用", False),
    ("reference_template", "yellow", "无前提", "通用范本不适用", False),
])
def test_区块效力空引文放行边界(settings, authority, severity, condition, reason, exempt):
    cp = dict(CP, severity=severity, structured_spec_json=dict(section_authority=authority, condition=condition))
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason=reason, evidence_refs=[])))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model,
                                      tender_switches={"allow_import": "no"})
    assert [f.level for f in result.findings] == ([] if exempt else ["need_human"])


@pytest.mark.parametrize("authority", ["background_info", "general_template"])
@pytest.mark.parametrize("reason,condition", [
    ("通用范本不适用", "若本项目允许进口产品"),
    ("前提不适用", "若本项目允许进口产品"),
    ("前提不适用", None),
])
@pytest.mark.parametrize("fields", [
    dict(severity="red"),
    dict(severity="yellow", is_star_clause=True),
    dict(severity="commercial", is_star_clause=False, source_refs_json=[None, {}, {"is_star_clause": True}]),
])
def test_区块效力不豁免红灯或星号(settings, authority, reason, condition, fields):
    spec = dict(section_authority=authority, condition=condition)
    cp = dict(CP, structured_spec_json=spec, **fields)
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason=reason, evidence_refs=[])))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model,
                                      tender_switches={"allow_import": "no"})
    assert [f.level for f in result.findings] == ["need_human"]


@pytest.mark.parametrize("status,refs", [
    ("pass", [dict(doc_id=str(DOC), page=2, quote="不存在的依据")]),
    ("need_human", []),
])
def test_区块效力不豁免失实引文或人工核查(settings, status, refs):
    cp = dict(CP, severity="yellow", structured_spec_json=dict(section_authority="background_info"))
    model = FakeModelClient(settings, json.dumps(dict(status=status, diff_reason="不适用", evidence_refs=refs)))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model)
    assert [f.level for f in result.findings] == ["need_human"]


@pytest.mark.parametrize("condition,switches,reason,verified", [
    ("若本项目不允许进口产品", {"allow_import": "yes"}, "前提不适用，项目允许进口", True),
    ("本项目接受联合体投标时", {"allow_consortium": "no"}, "前提不适用，项目不接受联合体", True),
    ("若本项目不允许进口产品", {"allow_import": "no"}, "前提不适用", False),
    ("若本项目不允许进口产品", {"allow_import": "unknown"}, "前提不适用", False),
    ("若本项目不允许进口产品", {"allow_import": "yes"}, "已响应", False),
    ("若本项目不允许进口产品", None, "前提不适用", False),
    ("若本项目不允许进口产品或涉及节能清单", {"allow_import": "yes"}, "前提不适用", False),
    ("所投产品属于节能清单时", {"allow_import": "yes"}, "前提不适用", False),
    ("投标人代表非法定代表人时", {"allow_consortium": "no"}, "前提不适用", False),
])
def test_仅项目开关直接否定前提时无投标引文可过(settings, condition, switches, reason, verified):
    cp = dict(CP, structured_spec_json={"condition": condition})
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason=reason, evidence_refs=[])))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model, tender_switches=switches)
    assert [f.level for f in result.findings] == ([] if verified else ["need_human"])


@pytest.mark.parametrize("severity,condition,exempt", [
    ("yellow", "若为残疾人福利性单位", True),
    ("yellow", "监狱企业参与时", True),
    ("yellow", "申请优先采购", True),
    ("yellow", "投报多包时", True),
    ("yellow", "申请可选加分时", True),
    ("commercial", "若提供附加服务", True),
    ("format", "若附图", True),
    ("red", "申请优先采购", False),
    ("yellow", "强制节能产品优先采购", False),
    ("yellow", "进口产品优先采购", False),
    ("yellow", "联合体投报多包", False),
    ("yellow", "专门面向监狱企业", False),
    ("yellow", "残疾人福利性单位预留份额", False),
    ("commercial", "强制节能产品", False),
    ("yellow", "非强制", False),
    ("yellow", "若提供附加服务", False),
    ("format", " 无前提 ", False),
    ("format", "  ", False),
    ("yellow", "", False),
])
def test_无投标引文的可选前提豁免边界(settings, severity, condition, exempt):
    cp = dict(CP, severity=severity, structured_spec_json=dict(condition=condition, proof_required="none"))
    model = FakeModelClient(settings, json.dumps(dict(status="pass", diff_reason="前提不适用", evidence_refs=[])))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model)
    assert [f.level for f in result.findings] == ([] if exempt else ["need_human"])


@pytest.mark.parametrize("status,reason,refs", [
    ("pass", "已响应", []),
    ("pass", "前提不适用", [dict(doc_id=str(DOC), page=2, quote="无法核实的引文")]),
    ("need_human", "前提不适用", []),
])
def test_可选条件不豁免其他结论或失实引文(settings, status, reason, refs):
    cp = dict(CP, severity="yellow", structured_spec_json=dict(condition="投报多包时"))
    model = FakeModelClient(settings, json.dumps(dict(status=status, diff_reason=reason, evidence_refs=refs)))
    result = review_single_checkpoint(cp, [PAGE], tenant_id="t", model_client=model)
    assert [f.level for f in result.findings] == ["need_human"]


def test_全书概览缺省使用本轮页数(settings):
    assert _format_bid_overview([], [], None) == (
        '<bid_overview total_pages="0" sent_pages="0" sent_page_nos="none" '
        'readable_scan_pages="none" unreadable_pages="none" readable_scan_titles="none"/>')
    assert _format_bid_overview([PAGE, PAGE], None, [7, 7]) == (
        '<bid_overview total_pages="3" sent_pages="2" sent_page_nos="2" '
        'readable_scan_pages="2" unreadable_pages="7" '
        'readable_scan_titles="2:营业执照有效期至二〇二八年，开标一览表"/>')
    requests = []

    def respond(req):
        requests.append(req)
        return '{"status":"need_human","diff_reason":"待核对"}'

    review_single_checkpoint(CP, [dict(PAGE, parse_route="native")], tenant_id="t",
                             model_client=FakeModelClient(settings, respond))
    request, = requests
    assert '<sent_scope sent_pages="1" sent_page_nos="2" candidate_pages="1" truncated="false"/>' in request.user_prompt
    assert ('<bid_overview total_pages="1" '
            'readable_scan_pages="none" unreadable_pages="none" readable_scan_titles="none"/>') in request.user_prompt


def test_全书概览扫描标题跨页去页眉并按页码排序去重():
    native = dict(PAGE, parse_route="native", extracted_text="设备采购项目\n目录")
    license_page = dict(PAGE, page_no=4, extracted_text=(
        "\n  设备 采购\t项目 \n第 4 页\n| :--- | ---: |\n附件：企业法人营业执照副本扫描件\n证照正文"))
    audit = dict(PAGE, page_no=6, extracted_text=(
        "某公司投标文件\n6\n- 6 -\n附件：2025   年度财务审计报告关键页扫描件\n审计正文"))
    overview = _format_bid_overview([native], [audit, native, license_page, audit], None)
    assert overview.endswith('readable_scan_titles="4:附件：企业法人营业执照副本扫描件;'
                             '6:附件：2025 年度财务审计报告关键页扫描件"/>')


def test_全书概览扫描标题清洗属性字符后截断至24字():
    page = dict(PAGE, extracted_text=" \t<>\"';&\n附件<\"资质'>; &\t  12345678901234567890\n正文")
    assert _format_bid_overview([page], None, None).endswith(
        'readable_scan_titles="2:附件资质 1234567890123456789"/>')


@pytest.mark.parametrize("page", [
    dict(PAGE, parse_route="native"),
    dict(PAGE, extracted_text="投标文件\n- 2 -\n---|:---:\n"),
    dict(PAGE, extracted_text=None),
])
def test_全书概览无扫描页或无有效标题时填none(page):
    assert _format_bid_overview([PAGE], [page], None).endswith('readable_scan_titles="none"/>')


def test_全书概览两页相同首行仍保留扫描标题():
    assert _format_bid_overview([PAGE, dict(PAGE, page_no=4)], None, None).endswith(
        'readable_scan_titles="2:营业执照有效期至二〇二八年，开标一览表;4:营业执照有效期至二〇二八年，开标一览表"/>')


def test_Worker缓存全书概览并隔离不可读正文(settings):
    settings.stage3_batch_review_enabled = False
    settings.stage3_llm_segment_scan_enabled = False
    ctx = Mock(attempt_count=1, max_attempts=3, checkpoint=CP, cost_cny=D(0), should_stop=lambda: False)
    db, conn = Mock(), Mock()
    db.tenant_tx.side_effect = lambda tenant: nullcontext(conn)
    loads, prompts = [], []

    def execute(sql, args):
        if "FROM app.projects" in sql:
            return Mock(fetchall=lambda: [])
        assert args == (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id)
        assert "p.parse_status <> 'ok'" in sql
        loads.append(sql)
        rows = [dict(PAGE, parse_status="ok"),
                dict(PAGE, page_no=8, parse_status="fast_fail", extracted_text="营业执照模糊残文"),
                dict(PAGE, page_no=3, parse_status="pending", extracted_text=None)]
        return Mock(fetchall=lambda: rows)

    def respond(req):
        prompts.append(req.user_prompt)
        return '{"status":"need_human","diff_reason":"待核对"}'

    conn.execute.side_effect = execute
    handlers = make_stage3_handlers(db, None, None, settings, model_client=FakeModelClient(settings, respond))
    handlers.check_checkpoint(ctx)
    ctx.checkpoint = dict(CP, id=uuid4())
    handlers.check_checkpoint(ctx)
    assert len(loads) == 1 and len(prompts) == 2
    overview = ('<bid_overview total_pages="3" '
                'readable_scan_pages="2" unreadable_pages="3,8" '
                'readable_scan_titles="2:营业执照有效期至二〇二八年，开标一览表"/>')
    assert all(overview in prompt and "模糊残文" not in prompt for prompt in prompts)
    assert all('<sent_scope sent_pages="1" sent_page_nos="2" candidate_pages="1" truncated="false"/>' in prompt for prompt in prompts)


@pytest.mark.parametrize("number,words,exceed", [
    (D(101), None, True), (D(90), "壹佰零壹元整", True), (None, "壹佰零壹元整", True),
    (D(100), "玖拾元整", False), (D(90), "无法辨认", False),
])
def test_低置信度仅超限追加红灯(number, words, exceed):
    row = replace(TOTAL, extract_status="low_confidence", line_total=number, amount_in_words=words)
    findings = evaluate_quotes([row], LIMITS, {})
    assert [f.finding_type for f in findings] == ["check_failed"] + (["ceiling_exceed"] if exceed else [])
    if exceed:
        assert findings[1].level == "red" and "低置信度待复核" in findings[1].diff_reason


@pytest.mark.parametrize("label", ["随设备交付，不另计", "随设备交付", "不另计", "不另计费", "不另行计价", "不另行计费"])
def test_随设备交付的拆解表独立核算(label):
    main = replace(INCLUDED, item_name="设备合计", line_total=D(90))
    sub = replace(INCLUDED, item_name=f"合计（{label}）")
    assert not evaluate_quotes([TOTAL, MAIN, main, PART, sub], LIMITS, {})
    f, = evaluate_quotes([TOTAL, MAIN, main, PART, replace(sub, line_total=D(101))], LIMITS, {})
    assert f.finding_type == "ceiling_exceed" and "附属子表" in f.diff_reason


@pytest.mark.parametrize("summary,last,words,ceiling,kind,hint", [
    (1395000, "1395000", None, 1400000, None, None),
    (1390000, "1395000", None, 1400000, "quote_math", "报价不一致"),
    (1390000, "1395000", None, 1394000, "ceiling_exceed", "小写总价 1395000元（超限"),
    (1395000, "1395000", "壹佰叁拾万元整", 1400000, "quote_math", "大写金额"),
    (1395000, "1395000", "壹佰伍拾万元整", 1400000, "ceiling_exceed", "大写总价 1500000.00元（超限"),
    (1395000, "1395000", "字迹模糊", 1400000, "quote_math", "大写金额无法辨认"),
    (1395000, "1395000.01", None, 1395000, "ceiling_exceed", "小写总价 1395000.01元（超限"),
    (1395000, "1395000.01", None, 1400000, "quote_math", "报价不一致"),
])
def test_各项合计只作总价候选仍逐一验限(summary, last, words, ceiling, kind, hint):
    rows = [replace(TOTAL, line_total=D(summary)),
            replace(INCLUDED, item_name="设备合计", line_total=D(1315000)),
            replace(INCLUDED, item_name="服务集成合计", line_total=D(80000)),
            replace(INCLUDED, item_name="各项合计", line_total=D(last), amount_in_words=words)]
    findings = evaluate_quotes(rows, [dict(LIMITS[0], max_ceiling_price=D(ceiling))], {})
    if not kind:
        assert not findings
        return
    f, = findings
    assert f.finding_type == kind and hint in f.diff_reason
    assert "分项报价表小计汇总 1395000元" in f.diff_reason and "2790000" not in f.diff_reason
    if words and words.endswith("整"):
        assert "报价不一致" in f.diff_reason


@pytest.mark.parametrize("explicit,last", [("grand_total", "60"), ("lot_total", "60"), (None, "60.02")])
def test_明确总价或超过一分不折叠小计(explicit, last):
    row = replace(INCLUDED, item_name="分类合计", line_total=D(60))
    rows = [TOTAL, row, replace(row, line_total=D(last))]
    if explicit:
        rows.append(replace(row, row_type=explicit))
    f, = evaluate_quotes(rows, LIMITS, {})
    assert f.finding_type == "ceiling_exceed" and "分项报价表小计汇总 120" in f.diff_reason


DELIVERY = "合同签订后60天内交货"
VALIDITY = "投标有效期自投标截止日起不得短于120日历天"
MILESTONES = "7天交货、20天安装调试"


def _numeric_review(settings, requirement, text, *, status="pass", reason="已响应", severity="red",
                    counter=None, fallback=False):
    page = dict(PAGE, page_no=7, extracted_text=text, page_content_sha256="c"*64,
                parse_route="native", bbox_index_json=[dict(start=0, end=len(text), bbox=[1, 2, 3, 4])])
    cp = dict(CP, severity=severity, summary=requirement if fallback else CP["summary"],
              structured_spec_json=None if fallback else {"scope": "in_bid", "requirement": requirement})
    requests = []

    def respond(req):
        requests.append(req)
        if req.purpose == "stage3_checkpoint_recheck":
            return counter
        return json.dumps(dict(status=status, diff_reason=reason,
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)]))

    kwargs = {} if fallback else {"all_pages": [PAGE, page]}
    result = review_single_checkpoint(cp, [PAGE, page] if fallback else [PAGE], tenant_id="t",
                                      model_client=FakeModelClient(settings, respond, prompt_tokens=2),
                                      red_pass_recheck=counter is not None, **kwargs)
    assert len(requests) == (3 if counter == "broken" else 2 if counter else 1)
    assert result.cost_cny == D(".002") * len(requests)
    if not fallback:
        assert all('page="7"' not in req.user_prompt for req in requests)
    return result.findings


@pytest.mark.parametrize("requirement,text,limit,actual", [
    (DELIVERY, "总计划工期 75 个日历天", 60, 75),
    (MILESTONES, "总工期为35日", 20, 35),
    ("履约期限不得超过30个工作日", "计划工期：31工作日", 30, 31),
    ("实施工期60日历日", "实施工期由原先50天调整为65自然日", 60, 65),
    ("供货期为60天", "交货期75天", 60, 75),
    ("须在60日内完成全部设备供货", "交货期：合同签订后 75 天", 60, 75),
    ("合同签订后7天内交货、20天内完成安装调试", "总工期：35天", 20, 35),
    ("投标有效期应不少于120天", "投标有效期：自开标之日起 90 日历天", 120, 90),
    ("投标有效期不低于120日", "投标有效期承诺为90自然日", 120, 90),
    ("投标有效期须为365天", "投标有效期自投标截止日起为364天", 365, 364),
    ("投标有效期应为15日", "投标有效期14日", 15, 14),
    (VALIDITY, "我方承诺投标有效期为90个日历天。", 120, 90),
    ("投标有效期须承诺120天", "投标有效期自投标截止之日起 90 日", 120, 90),
    ("投标有效期须为120自然日", "投标有效期由原来120日变更为90日", 120, 90),
    ("投标有效期不少于120天", "投标有效期为120天。投标有效期：90天", 120, 90),
])
def test_跨页红线引文只指向冲突正文(settings, requirement, text, limit, actual):
    f, = _numeric_review(settings, requirement, text)
    assert (f.finding_type, f.level) == ("compliance_gap", "red")
    assert str(limit) in f.diff_reason and str(actual) in f.diff_reason
    assert f.evidence_refs_json == [dict(bid_doc_id=str(DOC), bid_page=7, page_content_sha256="c"*64,
                                         bbox_json=[[1, 2, 3, 4]])]
    assert f.base_fingerprint == compute_base_fingerprint(CP["content_hash"], f.evidence_refs_json,
                                                         "compliance_gap", "red")


@pytest.mark.parametrize("requirement,text", [
    (MILESTONES, "总计划工期：20天，1 年试运行，3 年质保"),
    (DELIVERY, "履约工期为75工作日"),
    ("合同签订后60工作日内到货", "交货期为75个日历日"),
    (DELIVERY, "试运行总工期为365天，质保期3年，保修期计划工期为90天"),
    (DELIVERY, "总工期为90日历天（含试运行）"),
    (DELIVERY, "交货期由之前75个日历天修改为60日历天"),
    (DELIVERY, "目录\n总计划工期75日历天......12"),
    ("交货后30天内付款", "总工期75日历天"),
    ("交货期不少于60天", "总工期75日历天"),
    (VALIDITY, "投标有效期由原稿 90 日历天更新为 120 日历天"),
    (VALIDITY, "投标有效期120天，保证金退还期为30天"),
    (VALIDITY, "投标有效期自2026年12月22日起120天"),
    (VALIDITY, "投标有效期为90工作日"),
    (VALIDITY, "投标有效期90日历天更新为120日历天"),
    (VALIDITY, "原稿投标有效期为90日历天，现承诺投标有效期120天"),
    (DELIVERY, "总计划工期为75天的方案已作废"),
    (DELIVERY, "交货期：75天（违约处理）"),
    (DELIVERY, "投标响应：总工期为75天"),
    ("7工作日交货、20日历天安装", "总工期为35天"),
    ("投标有效期不低于366天", "投标有效期为90天"),
    ("投标有效期须为14天", "投标有效期为10天"),
])
def test_跨页规则排除旧值无关数字和不同单位(settings, requirement, text):
    assert not _numeric_review(settings, requirement, text)


@pytest.mark.parametrize("kwargs,level", [
    (dict(status="need_human"), "red"), (dict(fallback=True), "red"),
    (dict(counter='{"status":"pass","diff_reason":"已复核"}'), "red"), (dict(counter="broken"), "red"),
    (dict(counter='{"status":"pass","diff_reason":"前提不适用"}'), None),
    (dict(counter='{"status":"gap","diff_reason":"未定位","evidence_refs":[]}'), "red"),
    (dict(status="gap"), "red"), (dict(reason="前提不适用"), None),
    (dict(severity="yellow"), None), (dict(status="need_human", reason="前提不适用"), "need_human"),
])
def test_跨页核查复核顺序和兼容回退(settings, kwargs, level):
    findings = _numeric_review(settings, DELIVERY, "总计划工期为75天", **kwargs)
    if kwargs.get("counter") == "broken":
        failed, *findings = findings
        assert (failed.finding_type, failed.level) == ("check_failed", "red")
    assert [f.level for f in findings] == ([level] if level else [])
    if kwargs.get("status") == "gap":
        assert findings[0].diff_reason == "已响应"
    elif "未定位" in kwargs.get("counter", ""):
        assert findings[0].diff_reason == "未定位"
    elif level == "red":
        assert "75" in findings[0].diff_reason


def test_Worker跨页兜底不扩展模型检索页(settings):
    settings.stage3_batch_review_enabled = False
    settings.stage3_full_bid_prefix_enabled = False
    approved = "我方承诺合同签订后60天内交货"
    conflict = "总计划工期为75个日历天"
    pages = [dict(PAGE, extracted_text=approved),
             dict(PAGE, document_id=uuid4(), page_no=9, extracted_text="进度表\n" + conflict, page_content_sha256="d"*64)]
    db = Mock()
    conn = Mock()
    db.tenant_tx.side_effect = lambda tenant: nullcontext(conn)
    conn.execute.side_effect = lambda sql, args: Mock(fetchall=lambda: pages if "document_pages" in sql else [])
    settings.stage3_retrieval_top_k = 1
    settings.stage3_llm_segment_scan_enabled = False
    settings.stage3_red_pass_recheck_enabled = False
    requests = []

    def respond(req):
        requests.append(req)
        return json.dumps(dict(status="pass", diff_reason="已承诺",
                               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=approved)]))

    handlers = make_stage3_handlers(db, None, None, settings, model_client=FakeModelClient(settings, respond))
    ctx = Mock(attempt_count=1, max_attempts=3, checkpoint=dict(CP, summary=DELIVERY), cost_cny=D(0), should_stop=lambda: False)
    f, = handlers.check_checkpoint(ctx).findings
    request, = requests
    assert approved in request.user_prompt and conflict not in request.user_prompt
    assert ';9:进度表"' in request.user_prompt and 'page="9"' not in request.user_prompt
    assert f.level == "red" and f.evidence_refs_json == [
        dict(bid_doc_id=str(pages[1]["document_id"]), bid_page=9, page_content_sha256="d"*64, bbox_json=None)
    ]


def test_跨页同文重复只高亮冲突行(settings):
    first = "试运行总工期为75天\n"
    second = "总工期为75天"
    page = dict(PAGE, extracted_text=first + second, parse_route="native", bbox_index_json=[
        dict(start=0, end=len(first), bbox=[0, 1, 2, 3]),
        dict(start=len(first), end=len(first + second), bbox=[4, 5, 6, 7]),
    ])
    model = FakeModelClient(settings, lambda req: '{"status":"need_human","diff_reason":"待确认"}')
    f, = review_single_checkpoint(dict(CP, summary=DELIVERY), [page], tenant_id="t", model_client=model).findings
    assert f.level == "red" and f.evidence_refs_json[0]["bbox_json"] == [[4, 5, 6, 7]]


@pytest.mark.parametrize("bad", [dict(extract_status="failed"), dict(line_total=None)])
def test_嵌套合计按有效小计识别仍提示缺失(bad):
    row = replace(INCLUDED, item_name="合计", line_total=D(90))
    f, = evaluate_quotes([TOTAL, row, replace(row), replace(row, **bad)], LIMITS, {})
    assert f.finding_type == "quote_math" and "分项报价表小计汇总 90元" in f.diff_reason
    assert "未能可靠读取" in f.diff_reason or "缺少小计" in f.diff_reason


@pytest.mark.parametrize("total_type", ["grand_total", "lot_total"])
def test_多级服务分类汇总和测算子表分别核验(total_type):
    category = replace(PART, unit_price=None, quantity=None)
    total = replace(TOTAL, source_table_type="price_breakdown", row_type=total_type)
    subtotal = replace(INCLUDED, item_name="测算小计")
    part = replace(PART, item_name="清洁费", page_no=3, row_no=1)
    rows = [TOTAL, category, replace(category, line_total=D(70)), total,
            part, subtotal, replace(PART, unit_price=D(20), line_total=D(40)),
            replace(PART, unit_price=D(15), line_total=D(30)), replace(subtotal, line_total=D(70))]
    assert not evaluate_quotes(rows, MIN_LIMITS, {})
    rows[4] = replace(part, unit_price=D(9))
    f, = evaluate_quotes(rows, MIN_LIMITS, {})
    assert f.finding_type == "quote_math" and "第3页第1行" in f.diff_reason and "缺少" not in f.diff_reason
    limits = [dict(LIMITS[0], unit_price_limits_json=[dict(item_name="清洁费", max_unit_price_yuan=8)])]
    f, = evaluate_quotes(rows, limits, {})
    assert f.finding_type == "ceiling_exceed" and f.diff_reason.count("分项单价超限") == 1


@pytest.mark.parametrize("label,total_type,ceiling", [
    ("subtotal", "grand_total", 100),
    ("subtotal", "grand_total", 89),
    ("subtotal", "lot_total", 100),
    ("detail", "grand_total", 100),
])
def test_多级分类父行只汇总一次且真实超限仍报红(label, total_type, ceiling):
    # 第三类恰好等于前两类之和，已由总价验证的分类不能被当成中间累计。
    categories = [replace(INCLUDED, row_type=label, item_name=name, line_total=D(amount))
                  for name, amount in [("星帆组", 20), ("云舟组", 25), ("月桥组", 45)]]
    rows = [TOTAL, *categories, replace(TOTAL, source_table_type="price_breakdown", row_type=total_type)]
    for category in categories:
        rows.extend([
            replace(PART, item_name=category.item_name + "工时", unit_price=category.line_total / 5,
                    quantity=D(5), line_total=category.line_total),
            replace(INCLUDED, item_name="测算小计", line_total=category.line_total),
        ])
    findings = evaluate_quotes(rows, [dict(LIMITS[0], max_ceiling_price=D(ceiling))], {})
    if ceiling == 100:
        assert findings == []
    else:
        finding, = findings
        assert (finding.finding_type, finding.level) == ("ceiling_exceed", "red")
        assert "分项报价表小写总价 90元（超限" in finding.diff_reason
        assert "分项报价表小计汇总 90元（超限" in finding.diff_reason
        assert "报价不一致" not in finding.diff_reason


@pytest.mark.parametrize("change,split", [
    ({}, True), (dict(line_total=D("90.01")), True), (dict(line_total=D("90.02")), False),
    (dict(bid_doc_id=uuid4()), False), (dict(extract_status="low_confidence"), False),
])
def test_多级分类小计仅在同文件可靠总价一分内拆出子表(change, split):
    first = replace(INCLUDED, item_name="云塔组")
    second = replace(first, item_name="星港组", line_total=D(70))
    total = replace(TOTAL, source_table_type="price_breakdown", **change)
    main = [TOTAL, first, second, total]
    closing = replace(first, item_name="测算小计")
    children = [[PART, closing], [replace(PART, unit_price=D(35), line_total=D(70)),
                                  replace(closing, line_total=D(70))]]
    rows = [*main, *children[0], *children[1]]
    assert _split_subtables(rows) == ((main, children) if split else (rows, []))
    if not change:
        assert evaluate_quotes(rows, LIMITS, {}) == []


def test_多级服务一览表小计作为父行且不能自行匹配():
    sub = replace(INCLUDED, item_name="测算小计")
    parent = replace(sub, source_table_type="bid_summary", line_total=D("20.01"))
    rows = [TOTAL, parent, replace(parent, line_total=D("69.99")), PART, sub]
    assert not evaluate_quotes(rows, MIN_LIMITS, {})
    f, = evaluate_quotes([TOTAL, PART, sub], MIN_LIMITS, {})
    assert f.finding_type == "quote_math" and "低价" in f.diff_reason
    f, = evaluate_quotes([TOTAL, replace(PART, unit_price=None, quantity=None),
                          replace(TOTAL, source_table_type="price_breakdown")], LIMITS, {})
    assert "缺少单价或数量" in f.diff_reason


@pytest.mark.parametrize("summary,other_fees", [
    (1420000, []),
    (1420000, [("服务费用", 50000), ("集成费用", 30000)]),
    (1395000, [("服务费用", 25000), ("集成费用", 30000)]),
])
def test_无标签部件拆解不重加且保留一览表差异(summary, other_fees):
    def details(page, label, amounts, start=1):
        return [replace(DETAIL, page_no=page, row_no=i, item_name=f"{label}{i}",
                        quantity=D(1), unit_price=D(amount), line_total=D(amount))
                for i, amount in enumerate(amounts, start)]

    goods = replace(INCLUDED, source_table_type="bid_summary", page_no=7, item_name="货物费用",
                    line_total=D("1340000.00"))
    subtotal = replace(INCLUDED, page_no=8, item_name="合计", line_total=D("80000.00"))
    main = [
        replace(TOTAL, page_no=7, line_total=D(summary)), goods,
        *(replace(goods, item_name=name, line_total=D(amount)) for name, amount in other_fees),
        replace(DETAIL, page_no=8, row_no=1, item_name="设备1", quantity=D(4),
                unit_price=D(37500), line_total=D(150000)),
        *details(8, "设备", [150000] * 6 + [265000], start=2),
        replace(subtotal, item_name="设备合计", quantity=D(11), line_total=D("1315000.00")),
        *details(8, "服务", [10000] * 6 + [20000], start=10), subtotal,
        replace(TOTAL, source_table_type="price_breakdown", page_no=8,
                item_name="投标货物、服务及集成各项合计", line_total=D("1395000.00")),
    ]
    parts = [*details(9, "部件", [100000] * 13 + [15000]),
             replace(subtotal, page_no=9, line_total=D("1315000.00"))]
    rows = main + parts
    assert _split_subtables(rows) == (main, [parts])
    findings = evaluate_quotes(rows, [dict(LIMITS[0], max_ceiling_price=D(1450000))], {})
    if summary == 1395000:
        assert findings == []
    else:
        finding, = findings
        assert (finding.finding_type, finding.level) == ("quote_math", "need_human")
        assert "1420000" in finding.diff_reason and "1395000" in finding.diff_reason
        assert "2710000" not in finding.diff_reason


def test_无标签拆解匹配封闭段税前累计小计():
    sub = replace(INCLUDED, item_name="费用小计")
    main = [TOTAL, sub, replace(sub, line_total=D(60)),
            replace(sub, item_name="税前合计", line_total=D(80)),
            replace(sub, item_name="税金", line_total=D(10)), replace(TOTAL, source_table_type="price_breakdown")]
    parts = [replace(PART, unit_price=D(40), line_total=D(80)), replace(sub, line_total=D(80))]
    assert _split_subtables(main + parts) == (main, [parts])
    assert evaluate_quotes(main + parts, LIMITS, {}) == []


@pytest.mark.parametrize("price,amount,unit_limit,kind,hint", [
    (45, 90, None, None, None),
    (44, 90, None, "quote_math", "单价44"),
    (44, 88, None, "quote_math", "小计不一致"),
    (51, 102, None, "ceiling_exceed", "102元（超限"),
    (45, 90, 44, "ceiling_exceed", "分项单价超限"),
])
def test_无标签拆解匹配纯明细总价仍查算术与限价(price, amount, unit_limit, kind, hint):
    main = [TOTAL, MAIN, replace(TOTAL, source_table_type="price_breakdown")]
    parts = [replace(PART, item_name="控制模块", unit_price=D(price), line_total=D(amount)),
             replace(INCLUDED, item_name="合计", line_total=D(90))]
    limits = dict(LIMITS[0])
    if unit_limit:
        limits["unit_price_limits_json"] = [dict(item_name="控制模块", max_unit_price_yuan=unit_limit)]
    assert _split_subtables(main + parts) == (main, [parts])
    findings = evaluate_quotes(main + parts, [limits], {})
    if kind is None:
        assert findings == []
    else:
        finding, = findings
        assert (finding.finding_type, finding.level) == (kind, "red" if kind == "ceiling_exceed" else "need_human")
        assert hint in finding.diff_reason
        if not unit_limit:
            assert "附属子表1：" in finding.diff_reason


@pytest.mark.parametrize("total_change,subtotal_change,tail_amount,split", [
    (dict(line_total=D("90.01")), {}, "90", True),
    (dict(line_total=D("90.02")), {}, "90", False),
    (dict(extract_status="low_confidence"), {}, "90", False),
    (dict(line_total=None), {}, "90", False),
    (dict(bid_doc_id=uuid4()), {}, "90", False),
    ({}, dict(line_total=None), "90", False),
    ({}, dict(extract_status="failed"), "90", False),
    ({}, {}, "90.01", True),
    ({}, {}, "90.02", False),
])
def test_无标签拆解要求可靠小计和总价且各自容差一分(total_change, subtotal_change, tail_amount, split):
    sub = replace(INCLUDED, item_name="合计", line_total=D(90), quantity=D(2))
    total = replace(TOTAL, source_table_type="price_breakdown", **total_change)
    main = [MAIN, replace(sub, **subtotal_change), total]
    parts = [MAIN, replace(sub, quantity=None, line_total=D(tail_amount))]
    assert _split_subtables(main + parts) == ((main, [parts]) if split else (main + parts, []))


def test_无标签拆解不能跨文件或越过总价和一览表边界():
    sub = replace(INCLUDED, item_name="合计", line_total=D(90))
    total = replace(TOTAL, source_table_type="price_breakdown")
    section = [MAIN, replace(sub, quantity=D(2))]
    parts = [MAIN, sub]
    other_doc = uuid4()
    for rows in [
        [*section, total, *parts, replace(total, line_total=D(95))],
        [*section, total, sub],
        [*section, total, *(replace(r, bid_doc_id=other_doc) for r in parts)],
        [*section, TOTAL, total, *parts],
        [replace(MAIN, extract_status="low_confidence"), total, *parts],
        [replace(MAIN, line_total=D("90.02")), total, *parts],
    ]:
        assert _split_subtables(rows) == (rows, [])


def _period_rows(factors):
    return [replace(PART, unit_price=D(1), row_no=i, line_total=D(2 * k))
            for i, k in enumerate(factors, 1)]


@pytest.mark.parametrize("factor", [1, 3, 6, 12, 24, 36])
def test_统一周期乘数与单行算错(factor):
    rows = _period_rows([factor] * 5)
    total = replace(TOTAL, line_total=D(10 * factor))
    assert not evaluate_quotes([total, *rows], [], {})
    rows[2] = replace(rows[2], line_total=rows[2].line_total + 1)
    f, = evaluate_quotes([total, *rows], [], {})
    assert f.finding_type == "quote_math"
    assert f.diff_reason.count("×数量") == 1 and "第3行" in f.diff_reason
    assert f"为{factor * 2}元" in f.diff_reason


def test_统一周期分段不跨小计且附属表也能识别():
    sub = replace(INCLUDED, item_name="测算小计", line_total=D(48))
    parent = replace(sub, source_table_type="bid_summary")
    rows = [replace(TOTAL, line_total=D(60)), parent, replace(parent, line_total=D(12)),
            *_period_rows([12, 12]), sub, *_period_rows([3, 3]), replace(sub, line_total=D(12))]
    assert not evaluate_quotes(rows, LIMITS, {})


@pytest.mark.parametrize("factors", [[1, 1, 12, 12], [12, 12, 6, 6], [12] * 8 + [3, 3], [12], [12, 12, 11]])
def test_统一周期证据不足或混合时保留常规重算(factors):
    failed, f = evaluate_quotes(_period_rows(factors), [], {})
    assert (failed.finding_type, failed.level) == ("check_failed", "red")
    assert f.finding_type == "quote_math" and f"单价汇总 {2 * len(factors)}元" in f.diff_reason


@pytest.mark.parametrize("source", ["bid_summary", "price_breakdown"])
def test_税前累计小计与税金不重加且仍查大写和超限(source):
    sub = replace(INCLUDED, source_table_type=source, item_name="费用小计")
    before_tax = replace(sub, item_name="税前造价合计", line_total=D(80))
    rows = [TOTAL, sub, replace(sub, line_total=D(60)), before_tax,
            replace(sub, item_name="税金", line_total=D(10)), replace(TOTAL, source_table_type=source)]
    assert not evaluate_quotes(rows, MIN_LIMITS, {})
    for index, words in [(0, "玖拾壹元整"), (3, "柒拾玖元整")]:
        changed = rows.copy()
        changed[index] = replace(rows[index], amount_in_words=words)
        f, = evaluate_quotes(changed, MIN_LIMITS, {})
        assert f.finding_type == "quote_math" and "不一致" in f.diff_reason and "超限" not in f.diff_reason
        assert "小计汇总 90元" in f.diff_reason
    rows[3] = replace(before_tax, amount_in_words="壹佰零壹元整")
    f, = evaluate_quotes(rows, MIN_LIMITS, {})
    assert f.finding_type == "ceiling_exceed" and "101.00元" in f.diff_reason


def test_税前累计不能用零行凑够两项():
    sub = replace(TOTAL, row_type="subtotal", line_total=D(45))
    assert not evaluate_quotes([sub, replace(sub, line_total=D(0)), sub, TOTAL], LIMITS, {})


@pytest.mark.parametrize("text", [
    "营业执照有效期至2024年2月29日", "许可证 有效期限至：2024-02-29", "认证有效期截止日期为2024/2/29",
    "注册证 2023-03-01至2024-02-29", "合格证至2024年02月29日", "执业资格有效期截止2024.02.29",
    "安全生产许可 有效期至2024-02-29", "ISO 9001\n| 有效期至 | 2024-02-29 |",
    "GB/T 19001\n有效期至 2024 年 02 月 29 日", "YY/T 有效期限至2024-02-29",
])
def test_证照过期全书扫描与北京时间(text):
    page = dict(PAGE, extracted_text=text)
    f, = check_expired_certificates([page], "2024-02-29T16:00:00Z")
    assert f.finding_type == "compliance_gap" and f.level == "yellow"
    assert "2024-02-29" in f.diff_reason and "2024-03-01" in f.diff_reason
    assert f.evidence_refs_json == [dict(bid_doc_id=str(DOC), bid_page=2, page_content_sha256="b"*64)]
    assert not check_expired_certificates([page], date(2024, 2, 29))


@pytest.mark.parametrize("prefix,label", [
    ("附件1：须提供有效的质量管理体系认证证书（ISO9001）", "质量管理体系认证证书（ISO 9001）"),
    ("第3页 随标附 ISO/IEC   27001\n", "ISO/IEC 27001认证证书"),
    ("投标人须具备有效的安全生产许可证", "安全生产许可证"),
    ("附件：营业执照\n", "营业执照"),
    ("认证", "证照或认证"),
    ("附件二：第12页 随标附有效的食品经营许可证", "食品经营许可证"),
    ("须提供有效的认证证书", "证照或认证"),
    ("营业执照，须提供排污许可证", "排污许可证"),
    ("数据中心运行维护服务能力管理体系认证证书 ISO/IEC 27001", "数据中心运行维护…管理体系认证证书（ISO/IEC 27001）"),
    ("ISO 9001，信息安全管理体系认证证书 ISO/IEC27001", "信息安全管理体系认证证书（ISO/IEC 27001）"),
    ("质量管理体系认证证书\nGB/T19001", "质量管理体系认证证书（GB/T 19001）"),
])
def test_证照过期提醒优先使用本句证名和标准代号并去掉套话(prefix, label):
    page = dict(PAGE, extracted_text=prefix + "有效期至2024-02-29")
    f, = check_expired_certificates([page], "2025-01-01")
    assert f.diff_reason == f"第2页{label}有效期至2024-02-29，早于截标日2025-01-01，请核对是否已续期。"


@pytest.mark.parametrize("term", [
    "投标有效期", "合同履行期限", "合同期", "合同有效期", "服务期限", "服务期", "质保期", "维保", "运维",
    "业绩", "竣工", "验收", "中标", "发证日期", "签发日期", "成立日期", "税款所属期", "缴费", "审计",
    "开标", "截标", "长期", "永久",
])
def test_证照过期排除非证照期限及永久(term):
    page = dict(PAGE, extracted_text=f"资质证书\n{term} 2020-01-01至2021-12-31")
    assert not check_expired_certificates([page], "2025-01-01")


@pytest.mark.parametrize("text", [
    "证书有效期至2023-02-29", "证书有效期至2024年13月1日", "证书有效期至2024-02-290",
    "证书有效期至2024-02/01", "证书有效期至2026-01-01", "证书2020-01-01",
    "有效期至2021-12-31", "目录\n资质证书有效期至2021-12-31", "营业执照有效期长期", "证书永久",
])
def test_证照过期非法缺失未来和目录不报(text):
    assert not check_expired_certificates([dict(PAGE, extracted_text=text)], datetime(2025, 1, 1))


@pytest.mark.parametrize("deadline", [None, "", "2025-02-29", "unknown"])
def test_证照过期缺截标日不扫描(deadline):
    assert not check_expired_certificates([dict(PAGE, extracted_text="证书至2020年1月1日")], deadline)


def test_证照过期同页同日去重与已有问题过滤():
    page = dict(PAGE, parse_route="native", extracted_text=(
        "资质证书 发证日期2020年1月1日，有效期至2022-03-01；有效期至2022年3月1日。认证有效期至2023-04-01"))
    other = dict(PAGE, page_no=3, extracted_text="证书至2022年3月1日")
    pages = [page, other, page, dict(other, page_no=4, parse_status="fast_fail"),
             dict(other, page_no=5, readable=False)]
    f1, f2, f3 = check_expired_certificates(pages, "2025-01-01")
    assert [f.evidence_refs_json[0]["bid_page"] for f in [f1, f2, f3]] == [2, 2, 3]
    assert f1.diff_reason != f2.diff_reason
    existing = replace(f1, diff_reason="已过期，请核实")
    assert check_expired_certificates(pages, "2025-01-01", [existing]) == [f3]
    existing = replace(f1, diff_reason="2022年3月1日届满", evidence_refs_json=[])
    assert check_expired_certificates(pages, "2025-01-01", [existing]) == [f2]
    assert check_expired_certificates(pages, "2025-01-01", [replace(f1, diff_reason="缺签章")]) == [f1, f2, f3]
    assert len(check_expired_certificates([dict(other, document_id=uuid4(), page_no=2)], "2025-01-01",
                                          [replace(f1, diff_reason="已失效")])) == 1


def test_证照过期报价任务读取同轮已报问题并保留全书证据(settings):
    conn, db = Mock(), Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    pages = [dict(PAGE, extracted_text="证书有效期至2022年5月1日", bid_deadline=date(2025, 1, 1)),
             dict(PAGE, page_no=8, extracted_text="证书有效期至2023年5月1日")]
    existing = dict(finding_type="compliance_gap", level="red", diff_reason="证书已失效",
                    evidence_refs_json=[dict(bid_doc_id=str(DOC), bid_page=2)])
    conn.execute.return_value.fetchone.return_value = {"quote_requirement": "not_applicable"}
    conn.execute.return_value.fetchall.side_effect = [pages, [], [], [existing]]
    handlers = make_stage3_handlers(db, None, None, settings, model_client=None)
    ctx = SimpleNamespace(tenant_id=uuid4(), project_id=uuid4(), bid_batch_id=uuid4(), checkpoint_set_id=uuid4(),
                          run_id=uuid4(), cost_cny=D(0), should_stop=lambda: False)
    result = handlers.check_quotes(ctx)
    f, = result.findings
    assert isinstance(f, FindingDraft) and f.evidence_refs_json[0]["bid_page"] == 8
    assert result.items == [] and result.cost_cny == ctx.cost_cny == 0
    assert f.base_fingerprint == compute_base_fingerprint("global", f.evidence_refs_json, "compliance_gap", "yellow")
    assert conn.execute.call_args.args[1] == (ctx.tenant_id, ctx.run_id)


def _batch_cps(n=3):
    return [dict(CP, id=uuid4(), code=f"K{i}", category="资格与符合性", summary=f"要点{i}") for i in range(n)]


def _batch_row(i, status="pass", **kwargs):
    row = dict(cid=f"C{i:02}", status=status, diff_reason=f"依据{i}",
               evidence_refs=[dict(doc_id=str(DOC), page=2, quote=TEXT)])
    return row | kwargs


def _batch_json(*rows):
    return json.dumps(dict(results=rows))


def test_整书门槛及缓存隔离(settings):
    assert settings.stage3_full_bid_prefix_enabled and settings.stage3_batch_review_enabled
    assert (settings.stage3_full_bid_max_pages, settings.stage3_full_bid_max_chars) == (50, 38000)
    assert (settings.stage3_red_batch_size, settings.stage3_yellow_batch_size,
            settings.stage3_low_risk_batch_size, settings.stage3_long_cluster_max_pages) == (5, 6, 16, 14)
    empty = [dict(PAGE, extracted_text=text) for text in ("", " \n ", None)] + [dict(PAGE, parse_status="fast_fail")]
    assert not should_use_full_bid_prefix([]) and not should_use_full_bid_prefix(empty)
    pages = [dict(PAGE, page_no=i+1, extracted_text="文"*760) for i in range(50)]
    assert should_use_full_bid_prefix(pages + empty)
    assert not should_use_full_bid_prefix(pages, max_pages=49)
    assert not should_use_full_bid_prefix(pages, max_chars=37999)
    switches = dict(allow_import="no", allow_consortium="yes")
    key = build_static_bid_cache_key("a", pages, switches)
    assert len(key) == 32 and key.isascii() and int(key, 16)
    assert key == build_static_bid_cache_key("a", pages[::-1], dict(reversed(list(switches.items()))))
    assert key != build_static_bid_cache_key("b", pages, switches)
    assert key != build_static_bid_cache_key("a", pages, {})
    assert key != build_static_bid_cache_key("a", pages[:-1]+[dict(PAGE, page_content_sha256="x")], switches)


def test_分层批次稳定且人工项不入批():
    cps = _batch_cps(10)
    for i, severity in enumerate(["red", "red", "red", "yellow", "commercial", "format", "format", "commercial"]):
        cps[i]["severity"] = severity
    cps[2]["category"] = "商务与合同"
    cps[4]["structured_spec_json"] = {"proof_required": "statement"}
    cps[5]["structured_spec_json"] = {"proof_required": "evidence_doc"}
    cps[8]["structured_spec_json"] = {"scope": "non_bid_rule"}
    cps[9]["summary"] = "【平台另交】"
    batches = plan_checkpoint_batches(cps[::-1], red_batch_size=1, yellow_batch_size=2)
    assert batches == plan_checkpoint_batches(cps, red_batch_size=1, yellow_batch_size=2)
    assert [b.tier for b in batches] == ["red"]*3 + ["yellow"]*2 + ["low_risk"]
    assert len({b.batch_id for b in batches}) == 6
    assert {cp["id"] for b in batches for cp in b.checkpoints} == {cp["id"] for cp in cps[:8]}
    for batch in batches:
        assert {(checkpoint_tier(cp), cp["category"]) for cp in batch.checkpoints} == {(batch.tier, batch.category)}
        assert list(batch.checkpoints) == sorted(batch.checkpoints, key=lambda c: c["code"])


def test_整书同档跨类别连续切批且长书仍按类别聚簇():
    cps = []
    for severity, count in [("red", 18), ("yellow", 14), ("commercial", 20)]:
        for i, cp in enumerate(_batch_cps(count)):
            cp.update(severity=severity, category=f"分类{i % 7}", code=f"K{i % 3}")
            cps.append(cp)
    batches = plan_checkpoint_batches(cps[::-1])
    assert batches == plan_checkpoint_batches(cps)
    assert [(b.tier, len(b.checkpoints)) for b in batches] == [
        ("red", 5), ("red", 5), ("red", 4), ("red", 4),
        ("yellow", 6), ("yellow", 4), ("yellow", 4), ("low_risk", 16), ("low_risk", 4),
    ]
    for tier in ("red", "yellow", "low_risk"):
        expected = [cp for cp in cps if checkpoint_tier(cp) == tier]
        assert [cp for b in batches if b.tier == tier for cp in b.checkpoints] == sorted(
            expected, key=lambda cp: (cp["category"], cp["code"], str(cp["id"])),
        )
    assert all(b.category == "" for b in batches)
    clusters = plan_page_cluster_batches(cps, {str(cp["id"]): [PAGE] for cp in cps})
    assert len(clusters) == 21
    for batch in clusters:
        assert {(checkpoint_tier(cp), cp["category"]) for cp in batch.checkpoints} == {(batch.tier, batch.category)}


def test_长书页簇优先同页且不截断单条超限():
    cps = _batch_cps(6)
    numbers = [[3, 2, 1], [5, 6], [3, 1, 4, 3], [9, 8, 7, 6, 5], [], [5, 6, 7]]
    selected = {str(cp["id"]): [dict(PAGE, page_no=n) for n in ns] for cp, ns in zip(cps, numbers)}
    batches = plan_page_cluster_batches(cps[::-1], selected, max_cluster_pages=4)
    assert [[cp["code"] for cp in b.checkpoints] for b in batches] == [["K0", "K2"], ["K1", "K5"], ["K3"], ["K4"]]
    assert [[p["page_no"] for p in b.pages] for b in batches] == [[1, 2, 3, 4], [5, 6, 7], [5, 6, 7, 8, 9], []]
    cps = _batch_cps(8)
    selected = {str(cp["id"]): [PAGE] for cp in cps}
    assert [len(b.checkpoints) for b in plan_page_cluster_batches(cps, selected)] == [5, 3]
    assert [len(b.checkpoints) for b in plan_page_cluster_batches(cps, selected, red_batch_size=20)] == [6, 2]


def test_批审量化黄灯仅复核有正文引文且前提适用的通过项(settings):
    cps = [dict(cp, severity="yellow", summary="4小时内响应") for cp in _batch_cps(5)]
    answers = iter([
        _batch_json(_batch_row(1), _batch_row(2), _batch_row(3, evidence_refs=[]),
                    _batch_row(4, diff_reason="前提不适用"), _batch_row(5, "gap")),
        _batch_json(_batch_row(1), _batch_row(2)),
    ])
    model = FakeModelClient(settings, lambda req: next(answers))
    result = review_checkpoint_batch(cps, [PAGE], tenant_id="t", model_client=model, red_pass_recheck=True)
    assert result.recheck_batch_calls == 1 and result.recheck_fallback_count == 0
    assert [cp["code"] for cp in cps if result.results[str(cp["id"])].review_trace] == ["K0", "K1"]


def test_批审前缀与反方相同且只复核合格项(settings):
    cps, requests = _batch_cps(5), []
    cps[1]["severity"] = "yellow"
    cps[2].update(severity="yellow", structured_spec_json={"proof_required": "evidence_doc"})
    initial = _batch_json(_batch_row(1, diff_reason=None), _batch_row(2), _batch_row(3),
                          _batch_row(4, diff_reason="前提不适用"), _batch_row(5, evidence_refs=[]))
    counter = _batch_json(_batch_row(3, "gap"), _batch_row(1, diff_reason=""))
    model = FakeModelClient(settings, lambda r: requests.append(r) or next(answers), prompt_tokens=4)
    answers = iter([initial, counter])
    result = review_checkpoint_batch(cps, [PAGE, dict(PAGE, page_no=1)], tenant_id="t", model_client=model,
                                     red_pass_recheck=True, tender_switches={"allow_import": "no"}, cache_key="bid")
    first, second = requests
    assert all(r.system_prompt == STAGE3_CHECKPOINT_SYSTEM_PROMPT and r.cache_key == "bid"
               and r.reasoning_effort is None and r.response_model is CheckpointBatchReviewOutput for r in requests)
    assert first.user_prompt.split(STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT)[0].encode() == (
        second.user_prompt.split(STAGE3_BATCH_RECHECK_TAIL_PROMPT)[0].encode())
    for req, tail in zip(requests, [STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT, STAGE3_BATCH_RECHECK_TAIL_PROMPT]):
        positions = [req.user_prompt.index(tag) for tag in (
            "<tender_switches", "<bid_overview", 'page="1"', 'page="2"', "<sent_scope", tail, '<checkpoint cid="C01"',
        )]
        assert positions == sorted(positions)
        assert "sent_page" not in req.user_prompt[:positions[2]]
    assert '<checkpoint cid="C03"' in second.user_prompt and second.user_prompt.count("<checkpoint cid=") == 2
    assert result.recheck_batch_calls == 1 and result.recheck_fallback_count == 0
    assert result.cost_cny == D(".008")
    assert [[f.level for f in result.results[str(cp["id"])].findings] for cp in cps] == [
        [], [], ["yellow"], [], ["need_human"],
    ]


@pytest.mark.parametrize("mode", ["missing", "duplicate", "unknown", "invalid"])
def test_批审异常编号和格式错误逐条回退(settings, mode):
    cps, requests, costs = _batch_cps(), [], []
    rows = [_batch_row(3), _batch_row(1)]
    if mode == "duplicate":
        rows.extend([_batch_row(2), _batch_row(2)])
    if mode == "unknown":
        rows.append(_batch_row(42))

    def respond(req):
        requests.append(req)
        if req.response_model is CheckpointBatchReviewOutput:
            return "broken" if mode == "invalid" else _batch_json(*rows)
        return '{"status":"gap","diff_reason":"补审查出缺证"}'

    result = review_checkpoint_batch(
        cps, [PAGE], tenant_id="t", model_client=FakeModelClient(settings, respond, prompt_tokens=7),
        cache_key="bid", reasoning_effort="high", on_cost=costs.append,
    )
    fallback = 3 if mode == "invalid" else 1
    assert len(requests) == (5 if mode == "invalid" else 2)
    assert result.fallback_single_count == fallback and len(result.results) == 3
    assert result.cost_cny == sum(costs) == len(requests)*D(".007")
    assert all(r.cache_key == "bid" and r.reasoning_effort == "high" for r in requests)
    assert sum(len(r.findings) for r in result.results.values()) == fallback
    assert result.results[str(cps[1]["id"])].findings[0].level == "red"
    assert any(">要点1</checkpoint>" in r.user_prompt for r in requests if r.purpose == "stage3_checkpoint")


def test_批审仅对引文全部未核实的gap回退单审并保留费用(settings):
    cps, requests, costs = _batch_cps(), [], []
    invalid = dict(doc_id=str(DOC), page=2, quote="此处引用的文字在原文中不存在")
    valid = dict(doc_id=str(DOC), page=2, quote=TEXT)
    initial = _batch_json(
        _batch_row(1, "gap", evidence_refs=[]),
        _batch_row(2, "gap", evidence_refs=[invalid]),
        _batch_row(3, "gap", evidence_refs=[invalid, valid]),
    )

    def respond(req):
        requests.append(req)
        if req.purpose == "stage3_checkpoint_batch":
            return initial
        return json.dumps(dict(status="gap", diff_reason="单审确认缺少专节", evidence_refs=[valid]))

    result = review_checkpoint_batch(
        cps, [PAGE], tenant_id="t", on_cost=costs.append,
        model_client=FakeModelClient(settings, respond, prompt_tokens=7),
    )
    assert [r.purpose for r in requests] == ["stage3_checkpoint_batch", "stage3_checkpoint"]
    assert ">要点1</checkpoint>" in requests[1].user_prompt
    assert result.fallback_single_count == 1 and len(result.results) == 3
    assert costs == [D(".007"), D(".007")] and result.cost_cny == sum(costs)
    assert [[f.level for f in result.results[str(cp["id"])].findings] for cp in cps] == [["red"]] * 3
    finding, = result.results[str(cps[1]["id"])].findings
    assert finding.diff_reason == "单审确认缺少专节"
    assert finding.evidence_refs_json[0]["bid_page"] == 2


@pytest.mark.parametrize("n,missing", [(5, ()), (4, ()), (5, (2, 4))])
def test_反方每批最多三条且余项和缺号单审复用前缀(settings, n, missing):
    cps, requests = _batch_cps(n), []
    groups = [(1, 2, 3), (4, 5)] if n == 5 else [(1, 2, 3)]
    batches = iter(groups)

    def respond(req):
        requests.append(req)
        if req.purpose == "stage3_checkpoint_batch":
            return _batch_json(*(_batch_row(i) for i in range(1, n + 1)))
        if req.purpose == "stage3_checkpoint_batch_recheck":
            return _batch_json(*(_batch_row(i, "gap") for i in next(batches) if i not in missing))
        return '{"status":"gap","diff_reason":"单条复核确认缺失"}'

    result = review_checkpoint_batch(
        cps, [PAGE, dict(PAGE, page_no=1)], tenant_id="t", red_pass_recheck=True, cache_key="bid",
        model_client=FakeModelClient(settings, respond, prompt_tokens=3),
    )
    initial, *rechecks = requests
    prefix = initial.user_prompt.split(STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT)[0].encode()
    assert b"<sent_scope" in prefix and prefix.count(b"<untrusted_bid_page") == 2
    assert all(r.system_prompt.encode() == initial.system_prompt.encode() and r.cache_key == "bid"
               and r.user_prompt.encode().startswith(prefix) for r in rechecks)
    batch_requests = [r for r in rechecks if r.purpose == "stage3_checkpoint_batch_recheck"]
    singles = [r for r in rechecks if r.purpose == "stage3_checkpoint_recheck"]
    assert result.recheck_batch_calls == len(batch_requests) == len(groups)
    assert result.recheck_fallback_count == len(missing)
    assert len(singles) == len(missing) + (n == 4)
    for req, group in zip(batch_requests, groups):
        assert req.user_prompt.split(STAGE3_BATCH_RECHECK_TAIL_PROMPT)[0].encode() == prefix
        assert req.user_prompt.count("<checkpoint cid=") == len(group)
        assert all(f'<checkpoint cid="C{i:02}"' in req.user_prompt for i in group)
    assert result.fallback_single_count == 0 and result.cost_cny == len(requests) * D(".003")
    assert all(result.results[str(cp["id"])].findings[0].level == "red" for cp in cps)


@pytest.mark.parametrize("mode", ["missing", "duplicate", "broken", "one"])
def test_批量反方缺号只补反方且计费(settings, mode):
    cps, requests = _batch_cps(2), []
    initial = _batch_json(_batch_row(1, "gap" if mode == "one" else "pass"), _batch_row(2))

    def respond(req):
        requests.append(req)
        if len(requests) == 1:
            return initial
        if req.response_model is CheckpointBatchReviewOutput:
            if mode == "broken":
                return "bad"
            return _batch_json(_batch_row(1), *([_batch_row(2)]*2 if mode == "duplicate" else []))
        return '{"status":"gap","diff_reason":"缺失必交材料"}'

    result = review_checkpoint_batch(cps, [PAGE], tenant_id="t", red_pass_recheck=True,
                                     model_client=FakeModelClient(settings, respond, prompt_tokens=3))
    assert result.recheck_batch_calls == {"one": 0, "broken": 2}.get(mode, 1)
    assert result.recheck_fallback_count == {"one": 0, "broken": 0}.get(mode, 1)
    assert result.fallback_single_count == 0 and result.cost_cny == len(requests)*D(".003")
    if mode == "broken":
        assert len(requests) == 3 and len(result.results) == 2
        for review in result.results.values():
            finding, = review.findings
            assert (finding.finding_type, finding.level) == ("check_failed", "red")
            assert review.review_trace["error"] == "ModelOutputError"
        return
    assert requests[-1].purpose == "stage3_checkpoint_recheck" and ">要点1</checkpoint>" in requests[-1].user_prompt
    assert all(r.user_prompt.partition("<sent_scope")[0] == requests[0].user_prompt.partition("<sent_scope")[0]
               and r.system_prompt == requests[0].system_prompt for r in requests)
    assert result.results[str(cps[1]["id"])].findings[0].level == "red"


def test_批审单审证据目录豁免和跨页冲突逐字段一致(settings):
    cps = _batch_cps(5)
    cps[0]["structured_spec_json"] = dict(requirement=DELIVERY)
    cps[3]["severity"] = "format"
    cps[4]["structured_spec_json"] = dict(condition="若本项目允许进口产品")
    toc = "目 录\n第二部分 商务\n一、交货期"
    pages = [PAGE, dict(PAGE, page_no=3, extracted_text=toc)]
    rows = [_batch_row(1), _batch_row(2, evidence_refs=[]),
            _batch_row(3, evidence_refs=[dict(doc_id=str(DOC), page=3, quote=toc)]),
            _batch_row(4, evidence_refs=[], diff_reason="前提不适用"),
            _batch_row(5, evidence_refs=[], diff_reason="前提不适用")]
    opts = dict(tenant_id="t", all_pages=pages+[dict(PAGE, page_no=7, extracted_text="交货期75天")],
                tender_switches={"allow_import": "no"})
    result = review_checkpoint_batch(cps, pages, model_client=FakeModelClient(settings, _batch_json(*rows)), **opts)
    for cp, row in zip(cps, rows):
        single = json.dumps({k: v for k, v in row.items() if k != "cid"})
        assert result.results[str(cp["id"])] == review_single_checkpoint(
            cp, pages, model_client=FakeModelClient(settings, single), **opts,
        )
    findings = [result.results[str(cp["id"])].findings for cp in cps]
    assert findings[0][0].level == "red" and findings[0][0].evidence_refs_json[0]["bid_page"] == 7
    assert findings[1][0].level == "need_human" and "目录" in findings[2][0].diff_reason
    assert findings[3:] == [[], []]
    empty = review_checkpoint_batch(cps, [], model_client=None, tenant_id="t")
    assert len(empty.results) == 5 and not empty.cost_cny
    assert all(r.findings[0].level == "need_human" for r in empty.results.values())


def test_整书审查分档预热再并发并透传档位(settings, monkeypatch):
    from bid_precheck import stage3_reviewer
    cps = _batch_cps(6)
    cps[1]["severity"] = "yellow"
    for cp in cps[3:]:
        cp["severity"] = "commercial"
    cps.append(dict(CP, summary="【平台另交】"))
    calls, costs = [], []
    barrier = Barrier(2)
    lock = Lock()

    def respond(req):
        with lock:
            calls.append(req)
            number = len(calls)
        if number > 2:
            barrier.wait(timeout=4)
        return '{"status":"gap","diff_reason":"不满足要求"}'

    class Pool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            # 计费回调发生在请求返回后。两档预热都必须在提交并发任务之前完成。
            assert len(costs) >= 2
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(stage3_reviewer, "ThreadPoolExecutor", Pool)
    result, cost, stats = review_bid_checkpoints(
        cps[::-1], [PAGE, dict(PAGE, parse_status="fast_fail", page_no=4, extracted_text="不可读残文")],
        pages_by_cp_id={}, full_bid_prefix=True, red_batch_size=1, yellow_batch_size=1, low_risk_batch_size=1,
        low_risk_reasoning_effort="none", max_workers=2, tenant_id="t", on_cost=costs.append,
        model_client=FakeModelClient(settings, respond, prompt_tokens=3),
    )
    assert stats["batch_count"] == 6 and stats["full_bid_prefix"] and len(result) == 7
    assert not result[str(cps[-1]["id"])].findings
    assert cost == sum(costs) == D(".018")
    assert ">要点0</checkpoint>" in calls[0].user_prompt and ">要点3</checkpoint>" in calls[1].user_prompt
    assert len({r.cache_key for r in calls}) == 1 and calls[0].cache_key
    for req in calls:
        assert TEXT in req.user_prompt and "不可读残文" not in req.user_prompt
        assert req.reasoning_effort == ("none" if 'severity="commercial"' in req.user_prompt else None)


@pytest.mark.parametrize("error", [ModelTransientError, ModelPermanentError])
def test_编排临时错误只重试一次永久错误停止提交(settings, error):
    cps, calls = _batch_cps(5), []

    def respond(req):
        calls.append(req)
        if len(calls) > 1:
            raise error("模拟异常")
        return '{"status":"gap","diff_reason":"不满足要求"}'

    with pytest.raises(error):
        review_bid_checkpoints(cps, [PAGE], tenant_id="t", red_batch_size=1, max_workers=1,
                               model_client=FakeModelClient(settings, respond))
    assert len(calls) == (3 if error is ModelTransientError else 2)


def _batch_worker_fixture(cps, settings, model, embedding=None):
    ctx = JobContext(uuid4(), uuid4(), uuid4(), "check_checkpoint", cps[0]["id"], 1, 3, uuid4(), uuid4(),
                     False, Event(), Event(), checkpoint=cps[0], project_id=uuid4())
    db, conn = Mock(), Mock()
    db.tenant_tx.side_effect = lambda tenant: nullcontext(conn)

    def execute(sql, args):
        if "FROM app.projects" in sql or "FROM app.review_runs" in sql:
            rows = []
        elif "FROM app.checkpoints" in sql:
            rows = cps
        else:
            rows = [PAGE]
        return Mock(fetchall=lambda: rows)
    conn.execute.side_effect = execute
    handlers = make_stage3_handlers(db, None, None, settings, model_client=model, embedding_client=embedding)
    return ctx, handlers


def test_Worker并发批次只收一次且隔离租户和轮次(settings):
    cps, calls = _batch_cps(), []
    barrier = Barrier(3)

    def respond(req):
        calls.append(req)
        return _batch_json(*[_batch_row(i, "gap") for i in (3, 1, 2)])

    ctx, handlers = _batch_worker_fixture(cps, settings, FakeModelClient(settings, respond, prompt_tokens=9))

    def check(cp):
        barrier.wait(timeout=5)
        return handlers.check_checkpoint(replace(ctx, checkpoint=cp, target_id=cp["id"], job_id=uuid4()))

    with ThreadPoolExecutor(max_workers=3) as pool:
        reviews = list(pool.map(check, cps))
    assert [r.findings[0].checkpoint_id for r in reviews] == [cp["id"] for cp in cps]
    assert sorted(r.cost_cny for r in reviews) == [0, 0, D(".009")] and len(calls) == 1
    for other in (replace(ctx, run_id=uuid4()), replace(ctx, tenant_id=uuid4())):
        assert handlers.check_checkpoint(other).cost_cny == D(".009")
    assert len(calls) == 3 and calls[0].cache_key != calls[-1].cache_key


def test_Worker等待可取消失败会释放同批并允许重试(settings):
    cps, started, resume, calls = _batch_cps(), Event(), Event(), []

    def respond(req):
        calls.append(req)
        if len(calls) == 1:
            started.set()
            resume.wait(timeout=5)
            raise ModelTransientError("暂时不可用")
        return _batch_json(*[_batch_row(i, "gap") for i in (1, 2, 3)])

    ctx, handlers = _batch_worker_fixture(cps, settings, FakeModelClient(settings, respond, prompt_tokens=4))
    cancelled = replace(ctx, checkpoint=cps[1], cancel_event=Event())
    with ThreadPoolExecutor(max_workers=3) as pool:
        owner = pool.submit(handlers.check_checkpoint, ctx)
        assert started.wait(timeout=4)
        waiting = pool.submit(handlers.check_checkpoint, cancelled)
        retry = pool.submit(handlers.check_checkpoint, replace(ctx, checkpoint=cps[2]))
        cancelled.cancel_event.set()
        try:
            with pytest.raises(CancelledError):
                waiting.result(timeout=3)
        finally:
            resume.set()
        with pytest.raises(ModelTransientError):
            owner.result(timeout=3)
        assert retry.result(timeout=3).cost_cny == D(".004")
    assert handlers.check_checkpoint(ctx).cost_cny == 0 and len(calls) == 2


def test_Worker批审取消保留已支付费用且不再补审(settings):
    cps, calls = _batch_cps(), []

    def respond(req):
        calls.append(req)
        ctx.cancel_event.set()
        return "broken"

    ctx, handlers = _batch_worker_fixture(cps, settings, FakeModelClient(settings, respond, prompt_tokens=4))
    with pytest.raises(CancelledError):
        handlers.check_checkpoint(ctx)
    assert len(calls) == 1 and ctx.cost_cny == D(".004")


def test_Worker长书预取去重向量且分段扫描同批只结算一次(settings, monkeypatch):
    from bid_precheck import retrieval

    settings.stage3_full_bid_prefix_enabled = False
    cps, calls = _batch_cps(), []
    cps[2]["summary"] = cps[0]["summary"]
    lookup = Mock(return_value=[(str(DOC), 2)])
    monkeypatch.setattr(retrieval, "retrieve_vector_pages", lookup)
    embedding = Mock(model_name="test")
    embedding.embed.return_value = [[1.0], [2.0]]

    def respond(req):
        calls.append(req)
        if req.purpose == "stage3_segment_scan":
            return '{"matches":[]}'
        return _batch_json(*[_batch_row(i, "gap") for i in (1, 2, 3)])

    ctx, handlers = _batch_worker_fixture(cps, settings, FakeModelClient(settings, respond, prompt_tokens=2), embedding)
    reviews = [handlers.check_checkpoint(replace(ctx, checkpoint=cp)) for cp in cps]
    assert [r.cost_cny for r in reviews] == [D(".004"), 0, 0]
    assert [r.purpose for r in calls] == ["stage3_segment_scan", "stage3_checkpoint_batch"]
    assert [r.reasoning_effort for r in calls] == ["none", None]
    assert lookup.call_count == 2
    embedding.embed.assert_called_once_with(["要点0", "要点1"], tenant_id=ctx.tenant_id)


def test_集成_批审从来源识别背景说明中的星号(client, data, worker_db, superuser, dev_settings):
    login(client, "a_biz")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    cp = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"], locked=False,
                              checkpoints_spec=[("K1", "yellow", "现状说明"), ("K2", "yellow", "系统列表")])
    star_id = cp["checkpoint_ids"][1]
    superuser.execute(
        """UPDATE app.checkpoints
              SET status='locked', structured_spec_json='{"section_path":"项目背景","section_authority":"background_info"}',
                  source_refs_json=jsonb_build_array(jsonb_build_object('page', 1, 'is_star_clause', id=%s))
            WHERE checkpoint_set_id=%s""", (star_id, cp["id"]),
    )
    superuser.execute(
        "UPDATE app.checkpoint_sets SET status='locked', locked_by=%s, locked_at=now() WHERE id=%s",
        (ids["ua_biz"], cp["id"]),
    )
    batch = _create_sealed_batch(client, pid, "bid", [1])
    calls = []

    def respond(req):
        calls.append(req)
        return _batch_json(*[_batch_row(i, diff_reason="属背景说明，不适用", evidence_refs=[]) for i in (1, 2)])

    settings = dev_settings.model_copy(update=dict(stage3_batch_review_enabled=True, stage3_full_bid_prefix_enabled=True))
    handlers = make_stage3_handlers(worker_db, None, None, settings, model_client=FakeModelClient(settings, respond))
    handlers.parse_page = lambda ctx: ParsedPageResult("native", "b"*64, TEXT, [])
    run = client.post(f"/api/projects/{pid}/review-runs", json=dict(
        bid_batch_id=batch["id"], checkpoint_set_id=cp["id"], entry_mode="formal",
    ))
    assert run.status_code == 201
    _drain(ReviewWorker(worker_db, handlers=handlers))
    request, = calls
    assert request.user_prompt.count('section="项目背景" authority="background_info"') == 2
    rows = superuser.execute("SELECT checkpoint_id,level FROM app.review_findings WHERE run_id=%s",
                             (run.json()["id"],)).fetchall()
    assert [(str(r["checkpoint_id"]), r["level"]) for r in rows] == [(star_id, "need_human")]


def test_集成_Worker整书三条合审零扫描零向量且费用只记一次(
    client, data, dev_settings, worker_db, superuser,
):
    login(client, "a_biz")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    cp = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"],
                              checkpoints_spec=[(f"K{i}", "red", f"要点{i}") for i in (1, 2, 3)])
    batch = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()["id"]
    writer, out = PdfWriter(), io.BytesIO()
    _make_text_page(writer, [(60, 600, "Technical response and delivery schedule", 12)])
    writer.write(out)
    upload = client.put(f"/api/batches/{batch}/documents", content=out.getvalue(),
                        headers={"X-File-Name": "bid.pdf"})
    assert upload.status_code == 201
    assert client.post(f"/api/batches/{batch}/seal").status_code == 200
    settings = dev_settings.model_copy(update=dict(llm_input_price_cny_per_1m=D(1000),
                                                   llm_output_price_cny_per_1m=D(0),
                                                   stage3_batch_review_enabled=True,
                                                   stage3_full_bid_prefix_enabled=True,
                                                   stage3_llm_segment_scan_enabled=True))
    calls, embedding = [], Mock(model_name="test")

    def respond(req):
        calls.append(req)
        return _batch_json(*[_batch_row(i, "gap", evidence_refs=[]) for i in (2, 3, 1)])

    storage = ObjectStorage(settings)
    with closing(PdfDiskCache(storage)) as cache:
        handlers = make_stage3_handlers(
            worker_db, storage, cache, settings, embedding_client=embedding,
            model_client=FakeModelClient(settings, respond, prompt_tokens=11),
        )
        worker = ReviewWorker(worker_db, handlers=handlers)
        for _ in range(2):
            calls.clear()
            run = client.post(f"/api/projects/{pid}/review-runs", json=dict(
                bid_batch_id=batch, checkpoint_set_id=cp["id"], entry_mode="formal",
            ))
            assert run.status_code == 201
            rid = run.json()["id"]
            _drain(worker)
            assert [r.purpose for r in calls] == ["stage3_checkpoint_batch"]
            assert calls[0].cache_key and calls[0].reasoning_effort is None
            embedding.embed.assert_not_called()
            row = superuser.execute("SELECT status,cost_cny FROM app.review_runs WHERE id=%s", (rid,)).fetchone()
            assert row == dict(status="completed", cost_cny=D(".011"))
            rows = superuser.execute(
                """SELECT checkpoint_id,level,diff_reason FROM app.review_findings
                     WHERE run_id=%s AND checkpoint_id IS NOT NULL""", (rid,),
            ).fetchall()
            assert len(rows) == 3
            assert {(str(r["checkpoint_id"]), r["level"], r["diff_reason"]) for r in rows} == {
                (key, "red", f"依据{i}") for i, key in enumerate(cp["checkpoint_ids"], 1)
            }


@pytest.mark.parametrize("error", [ModelTransientError, ModelPermanentError])
def test_反方临时失败重试永久失败保留初审并报未完成(settings, error):
    row = _batch_row(1)
    del row["cid"]
    model = Mock()
    success = FakeModelClient(settings, json.dumps(row), prompt_tokens=5)
    model.call.side_effect = [success.call(ModelRequest("t", "s", "u", CheckpointReviewOutput)), error()]
    result = review_single_checkpoint(CP, [PAGE], tenant_id="t", model_client=model, red_pass_recheck=True)
    assert result.cost_cny == D(".005") and result.findings[0].finding_type == "check_failed"

    attempts, costs = [], []

    def call(req):
        attempts.append(req.purpose)
        if len(attempts) == 2:
            raise error()
        return success.call(req)

    model.call.side_effect = call
    if error is ModelPermanentError:
        result = review_bid_checkpoints([CP], [PAGE], tenant_id="t", model_client=model, on_cost=costs.append)
        assert result.results_by_cp_id[str(CP["id"])].findings[0].finding_type == "check_failed"
        assert len(attempts) == 2 and sum(costs) == D(".005")
    else:
        result = review_bid_checkpoints([CP], [PAGE], tenant_id="t", model_client=model, on_cost=costs.append)
        assert len(attempts) == 4 and sum(costs) == result.total_cost_cny == D(".015")


def test_编排长书仅送入合并页且人工可选(settings):
    cps = _batch_cps(2)
    manual = dict(CP, summary="【平台另交】")
    pages = [PAGE, dict(PAGE, page_no=1), dict(PAGE, page_no=9)]
    calls = []
    answer = _batch_json(_batch_row(1), _batch_row(2))
    result = review_bid_checkpoints(
        [manual, *cps], pages, full_bid_prefix=False, emit_manual=True, tenant_id="t",
        pages_by_cp_id={str(cps[0]["id"]): pages[:1], str(cps[1]["id"]): pages[:2]},
        model_client=FakeModelClient(settings, lambda req: calls.append(req) or answer, prompt_tokens=5),
    )
    assert not result.stats["full_bid_prefix"] and result.stats["batch_count"] == 1
    assert result.total_cost_cny == D(".010") and result.stats["recheck_batch_calls"] == 1
    assert result.results_by_cp_id[str(manual["id"])].findings[0].level == "need_human"
    assert len(calls) == 2 and all('sent_page_nos="1,2"' in r.user_prompt and 'page="9"' not in r.user_prompt
                                   for r in calls)


def test_批审与单审重试都耗尽费用无重计(settings):
    model = FakeModelClient(settings, "broken", prompt_tokens=6)
    costs = []
    for callback in (None, costs.append):
        with pytest.raises(ModelOutputError) as err:
            review_checkpoint_batch(_batch_cps(), [PAGE], tenant_id="t", model_client=model, on_cost=callback)
        assert err.value.cost_cny + sum(costs) == D(".024")


COLD_TEXT = "我方承诺全程冷链运输，温度记录仪于中标后另行采购"
COLD_CASES = [
    ("literal", "gap", COLD_TEXT, "red"),
    ("summary", "gap", "该投标人尚未配备温控设备", "need_human"),
    ("absent", "gap", None, "red"),
    ("human", "need_human", COLD_TEXT, "need_human"),
    ("broken", None, None, "red"),
    ("agree", "pass", COLD_TEXT, None),
]


def _cold_response(req, doc, status, quote):
    counter = req.purpose.endswith("_recheck")
    if counter and status is None:
        return "broken"
    text = quote if counter else COLD_TEXT
    answer = dict(status=status if counter else "pass", diff_reason="温控设备待核对" if counter else "冷链已承诺",
                  evidence_refs=[dict(doc_id=str(doc), page=1, quote=text)] if text else [])
    if req.response_model is CheckpointBatchReviewOutput:
        return _batch_json(*(dict(answer, cid=f"C{i:02}") for i in (1, 2)))
    return json.dumps(answer)


@pytest.mark.parametrize("case,status,quote,level", COLD_CASES)
@pytest.mark.parametrize("batch", [False, True])
def test_冷链单审与批审保留初判和异议(settings, case, status, quote, level, batch):
    calls = []
    pages = [dict(PAGE, page_no=1, extracted_text=COLD_TEXT)]
    model = FakeModelClient(settings, lambda req: calls.append(req.purpose) or _cold_response(req, DOC, status, quote),
                            prompt_tokens=1)
    opts = dict(tenant_id="t", model_client=model, red_pass_recheck=True)
    cps = [dict(cp, summary="冷链运输需有温控设备") for cp in _batch_cps(2)]
    if batch:
        result = review_checkpoint_batch(cps, pages, **opts)
        answers = list(result.results.values())
        assert len(answers) == 2
        assert result.recheck_fallback_count == (2 if case == "summary" else 0)
        assert calls.count("stage3_checkpoint_recheck") == result.recheck_fallback_count
    else:
        result = review_single_checkpoint(cps[0], pages, **opts)
        answers = [result]
    assert len(calls) == (3 if case == "broken" else 4 if batch and case == "summary" else 2)
    assert result.cost_cny == D(".001") * len(calls)
    for answer in answers:
        trace = answer.review_trace
        assert trace["initial"]["status"] == "pass" and trace["initial"]["diff_reason"] == "冷链已承诺"
        if case == "broken":
            assert trace["error"] == "ModelOutputError"
        else:
            assert trace["counter"]["status"] == status
        if level is None:
            assert not answer.findings
            continue
        f, = answer.findings
        assert f.level == level and f.finding_type == ("check_failed" if case == "broken" else "compliance_gap")
        if case == "summary":
            assert "初审通过" in f.diff_reason and "温控设备" in f.diff_reason
            assert "引文未能自动核实，请人工核对原文" in f.diff_reason
        assert len(f.evidence_refs_json) == int(case in ("literal", "human", "broken"))


@pytest.mark.parametrize("case,status,quote,level", COLD_CASES + [
    ("outage", None, None, "red"), ("recover", "pass", COLD_TEXT, None),
])
def test_集成_冷链反方从队列到执行回执(client, data, superuser, worker_db, settings, case, status, quote, level):
    login(client, "a_biz")
    ids = data["ids"]
    pid = _new_project(client)["id"]
    tender = _create_sealed_batch(client, pid, "tender_init", [1])
    cp = _seed_checkpoint_set(superuser, ids["ta"], pid, tender["id"], ids["ua_biz"],
                              checkpoints_spec=[("C1", "red", "冷链运输须有温控设备")])
    batch = _create_sealed_batch(client, pid, "bid", [1])
    doc = superuser.execute("SELECT id FROM app.documents WHERE batch_id=%s", (batch["id"],)).fetchone()["id"]
    attempts = []

    def reply(req):
        if req.purpose.endswith("_recheck"):
            attempts.append(req.purpose)
            if case == "outage" or (case == "recover" and len(attempts) == 1):
                raise ModelTransientError("模拟服务中断")
        return _cold_response(req, doc, status, quote)

    settings.stage3_batch_review_enabled = case != "recover"
    handlers = make_stage3_handlers(worker_db, None, None, settings, model_client=FakeModelClient(settings, reply))
    handlers.parse_page = lambda _: ParsedPageResult("native", "c"*64, COLD_TEXT, [])
    rid = client.post(f"/api/projects/{pid}/review-runs", json=dict(
        bid_batch_id=batch["id"], checkpoint_set_id=cp["id"], entry_mode="formal")).json()["id"]
    _drain(ReviewWorker(worker_db, handlers=handlers))
    url = f"/api/review-runs/{rid}"
    results = client.get(url + "/results").json()
    receipt = results["execution_receipt"]
    assert results["run"]["status"] == "completed"
    assert receipt == client.get(url).json()["execution_receipt"] == results["run"]["execution_receipt"]
    assert receipt["quotes_status"] == "not_applicable" and not receipt["quotes_items_count"]
    failed = case in ("outage", "broken")
    assert receipt["incomplete_check"] is receipt["zero_executed"] is failed
    assert receipt["checkpoints_failed"] == int(failed) and receipt["checkpoints_checked"] == int(not failed)
    assert [(f["finding_type"], f["level"]) for f in results["findings"]] == (
        [("check_failed" if failed else "compliance_gap", level)] if level else [])
    if failed:
        assert "初审通过，但反方复核未能完成" in results["findings"][0]["diff_reason"]
    job = superuser.execute("SELECT attempt_count,max_attempts FROM app.review_jobs WHERE run_id=%s AND job_type='check_checkpoint'",
                            (rid,)).fetchone()
    assert job["attempt_count"] == (job["max_attempts"] if case == "outage" else 2 if case == "recover" else 1)
    assert len(attempts) == (2 if case == "broken" else job["attempt_count"])


@pytest.mark.parametrize("requirement", ["required", "unknown", "not_applicable"])
@pytest.mark.parametrize("limits", [[], LIMITS, [dict(lot_code="A", budget_amount=D(100))],
                                    [dict(lot_code="A", min_abnormal_price=D(1))],
                                    [dict(lot_code="A", unit_price_limits_json=[{"item_name": "设备", "max_unit_price_yuan": 1}])]])
def test_报价页提空三态与限价优先(settings, requirement, limits):
    calls = []
    model = FakeModelClient(settings, lambda req: calls.append(req) or '{"items":[]}')
    items, findings, _ = extract_and_evaluate_quotes([PAGE], limits, tenant_id="t", model_client=model,
                                                      quote_requirement=requirement)
    skip = requirement == "not_applicable" and not limits
    assert not items and len(calls) == int(not skip)
    assert [(f.finding_type, f.level, f.diff_reason) for f in findings] == (
        [] if skip else [("check_failed", "red", "系统未完成核查，请人工核对")])


def test_部分包缺总价和全表低置信均报红():
    limits = [dict(lot_code="A", budget_amount=D(100)), dict(lot_code="B", min_abnormal_price=D(1))]
    rows = [replace(TOTAL, lot_code=k) for k in ("A", "B")]
    assert not evaluate_quotes(rows, limits, {})
    for invalid in (rows[:1], [replace(r, extract_status="low_confidence") for r in rows],
                    [rows[0], replace(rows[1], source_table_type="price_breakdown")]):
        f, = evaluate_quotes(invalid, limits, {})
        assert (f.finding_type, f.level, f.diff_reason) == ("check_failed", "red", "系统未完成核查，请人工核对")


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("declared,conflict,effective,expected", [
    ("no", False, "no", []), ("yes", False, "yes", ["need_human"]),
    ("no", True, "unknown", ["need_human"]),
])
def test_Worker优先使用本版约定且分包冲突不放行(settings, batch, declared, conflict, effective, expected):
    settings.stage3_batch_review_enabled = batch
    cp = dict(CP, code="CP-1", category="技术要求", summary="进口产品须附授权书",
              structured_spec_json={"condition": "若本项目允许进口产品"})
    ctx = JobContext(uuid4(), uuid4(), uuid4(), "check_checkpoint", cp["id"], 1, 3, uuid4(), uuid4(),
                     False, Event(), Event(), checkpoint=cp, project_id=uuid4())
    conn, db = Mock(), Mock()
    db.tenant_tx.side_effect = lambda _: nullcontext(conn)
    extra = dict(cp, id=uuid4(), summary="分包B允许进口产品", structured_spec_json={"scope": "non_bid_rule"})
    project = dict(tender_switches_json={"allow_import": declared},
                   outline_json={"tender_switches": {"allow_import": "yes" if declared == "no" else "no"}})
    conn.execute.return_value.fetchall.side_effect = [[PAGE], [project], [cp, extra] if conflict else [cp]]
    requests = []
    model = FakeModelClient(settings, lambda req: requests.append(req) or '{"status":"pass","diff_reason":"前提不适用"}')
    result = make_stage3_handlers(db, None, None, settings, model_client=model).check_checkpoint(ctx)
    assert [f.level for f in result.findings] == expected
    assert len(requests) == 1 and f'allow_import="{effective}"' in requests[0].user_prompt
    assert project["tender_switches_json"]["allow_import"] == declared
