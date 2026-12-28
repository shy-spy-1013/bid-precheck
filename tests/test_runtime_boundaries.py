"""本地故障注入，使用模拟传输、可控时钟和可观测的资源释放顺序。"""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing, nullcontext
from decimal import Decimal
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from PIL import Image
from pydantic import ValidationError

from bid_precheck import app, pdf_cache, pdf_parser, storage, worker
from bid_precheck.config import Settings
from bid_precheck.llm_client import (
    ConcurrencyLimiter, FakeModelClient, ModelConfigError, ModelOutputError, ModelPermanentError, ModelRequest,
    ModelTransientError, OpenAICompatibleEmbeddingClient, OpenAICompatibleModelClient,
)
from bid_precheck.tender_worker import TenderExecution


@pytest.fixture
def config(monkeypatch):
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    return Settings(_env_file=None, app_worker_password="test", app_web_password="test",
                    s3_access_key="test", s3_secret_key="test", llm_api_key="test",
                    embedding_api_key="test", llm_input_price_cny_per_1m=1000,
                    llm_output_price_cny_per_1m=2000, worker_concurrency=1)


@pytest.mark.parametrize("field,value", [
    ("worker_poll_interval_seconds", 0), ("worker_poll_interval_seconds", -1),
    ("worker_poll_interval_seconds", "inf"), ("worker_poll_interval_seconds", "nan"),
    ("worker_heartbeat_seconds", "nan"), ("worker_heartbeat_seconds", 150),
    ("worker_retry_base_delay_seconds", "nan"), ("worker_retry_max_delay_seconds", "nan"),
    ("worker_lease_seconds", 9), ("worker_lease_seconds", 3601), ("worker_concurrency", 0),
    ("db_pool_min", -1), ("db_pool_max", 0), ("worker_pool_min", -1),
    ("db_pool_min", 11), ("worker_pool_min", 11), ("upload_max_bytes", 0),
    ("footer_crop_ratio", 0.5), ("pdf_cache_ttl_seconds", 0), ("worker_retry_max_delay_seconds", 3601),
])
def test_invalid_runtime_options_fail_before_startup(config, field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, s3_access_key="test", s3_secret_key="test", **{field: value})


def test_pool_minimum_respects_effective_worker_capacity(config):
    cfg = Settings(_env_file=None, s3_access_key="test", s3_secret_key="test", worker_pool_min=12,
                   worker_concurrency=10, db_pool_min=0, worker_retry_base_delay_seconds=0)
    assert cfg.worker_config_fingerprint()["config"]["worker_pool_max"] == 12


@pytest.mark.parametrize("kwargs", [
    {"lease_seconds": 9}, {"heartbeat_seconds": float("nan")}, {"heartbeat_seconds": 0},
    {"lease_seconds": 10, "heartbeat_seconds": 5}, {"retry_base_delay": 2, "retry_max_delay": 1},
])
def test_invalid_worker_limits_rejected_without_running_jobs(kwargs):
    with pytest.raises(ValueError):
        worker.ReviewWorker(Mock(), **kwargs)


def test_worker_backoff_then_idle(monkeypatch):
    runner = worker.ReviewWorker(Mock(), cache=Mock())
    monkeypatch.setattr(runner, "run_once", Mock(side_effect=[RuntimeError(), False]))
    stop = Mock()
    stop.is_set.side_effect = [False, False, True]
    runner.run_forever(stop, poll_interval=0.2, error_backoff=0.4)
    assert [c.args for c in stop.wait.call_args_list] == [(0.4,), (0.2,)]
    runner.cache.sweep_expired.assert_called_once()


@pytest.mark.parametrize("failure", ["open", "model", "close"])
def test_worker_releases_owned_resources_on_start_or_shutdown_failure(config, monkeypatch, failure):
    db, files, cache, model = [Mock() for _ in range(4)]
    monkeypatch.setattr(worker, "Database", Mock(return_value=db))
    monkeypatch.setattr(storage, "ObjectStorage", Mock(return_value=files))
    monkeypatch.setattr(pdf_cache, "PdfDiskCache", Mock(return_value=cache))
    constructor = Mock(return_value=model)
    monkeypatch.setattr(worker, "OpenAICompatibleModelClient", constructor)
    config.vlm_enabled = False
    config.stage3_vector_rrf_weight = 0
    if failure == "open":
        db.open.side_effect = RuntimeError("open")
    elif failure == "model":
        constructor.side_effect = RuntimeError("model")
    else:
        db.close.side_effect = RuntimeError("close")
    stop = Event()
    stop.set()
    with pytest.raises(RuntimeError, match=failure):
        worker.run_worker_pool(config, stop_event=stop)
    db.close.assert_called_once()
    cache.close.assert_called_once()
    files.close.assert_called_once()
    if failure == "close":
        model.close.assert_called_once()


def test_partial_worker_start_stops_running_thread_before_closing_db(config, monkeypatch):
    config.worker_concurrency = 2
    config.worker_parse_only = True
    stop = Event()
    db, first, second = Mock(), Mock(), Mock()
    order = []
    second.start.side_effect = RuntimeError("thread unavailable")
    first.is_alive.return_value = True
    first.join.side_effect = lambda: order.append(("joined", stop.is_set()))
    db.close.side_effect = lambda: order.append(("closed", stop.is_set()))
    monkeypatch.setattr(worker, "Database", Mock(return_value=db))
    monkeypatch.setattr(worker.threading, "Thread", Mock(side_effect=[first, second]))
    with pytest.raises(RuntimeError, match="thread unavailable"):
        worker.run_worker_pool(config, handlers=Mock(), stop_event=stop)
    first.start.assert_called_once()
    second.join.assert_not_called()
    assert order == [("joined", True), ("closed", True)]


@pytest.mark.parametrize("separate", [True, False])
def test_s3_client_lifetime(config, monkeypatch, separate):
    internal, public = Mock(), Mock()
    monkeypatch.setattr(storage.boto3, "client", Mock(side_effect=[internal, public]))
    if separate:
        config.s3_public_endpoint = "https://example.org"
    obj = storage.ObjectStorage(config)
    obj.close()
    internal.close.assert_called_once()
    assert public.close.call_count == int(separate)


def test_failed_public_client_setup_closes_internal_client(config, monkeypatch):
    internal = Mock()
    config.s3_public_endpoint = "https://example.org"
    monkeypatch.setattr(storage.boto3, "client", Mock(side_effect=[internal, ValueError()]))
    with pytest.raises(ValueError):
        storage.ObjectStorage(config)
    internal.close.assert_called_once()


@pytest.mark.parametrize("code,status,expected", [
    ("NoSuchKey", 400, storage.ObjectNotFoundError), ("NotFound", 400, storage.ObjectNotFoundError),
    ("Other", 404, storage.ObjectNotFoundError), ("AccessDenied", 403, ClientError),
    ("Other", 503, ClientError),
])
def test_failed_download_discards_only_the_partial_file(config, tmp_path, monkeypatch, code, status, expected):
    s3 = Mock()
    monkeypatch.setattr(storage.boto3, "client", Mock(return_value=s3))
    dest = tmp_path / "sample.pdf"

    def download(bucket, key, stream):
        stream.write(b"partial")
        raise ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")

    s3.download_fileobj.side_effect = download
    with closing(storage.ObjectStorage(config)) as files:
        with pytest.raises(expected):
            files.download_file("key", dest)
        assert not dest.exists()
        dest.write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            files.download_file("key", dest)
        assert dest.read_bytes() == b"existing"
    s3.close.assert_called_once()


def test_lifespan_handles_database_startup_timeout(config, monkeypatch):
    from fastapi.testclient import TestClient

    database, files = Mock(), Mock()
    database.open.side_effect = TimeoutError()
    monkeypatch.setattr(app, "Database", Mock(return_value=database))
    monkeypatch.setattr(app, "ObjectStorage", Mock(return_value=files))
    with pytest.raises(TimeoutError), TestClient(app.create_app(config)):
        pytest.fail("服务启动失败后不应接受请求")
    database.close.assert_called_once()
    files.close.assert_called_once()


@pytest.mark.parametrize("cause", ["lost", "cancel", "error"])
def test_extraction_heartbeat_stops_on_lost_ownership_or_cancellation(cause):
    runner = worker.ReviewWorker(MagicMock())
    execution = TenderExecution(runner, uuid4(), uuid4())
    execution.owner = (execution.tenant_id, execution.job_id, runner.worker_id, 1)
    execution.finished = Mock()
    execution.finished.wait.side_effect = [False, True]
    conn = runner.db.tenant_tx.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.return_value = None if cause == "lost" else {"cancel_requested_at": True}
    if cause == "error":
        conn.execute.side_effect = TimeoutError()
    execution._heartbeat()
    assert execution.should_stop()
    assert execution.finished.wait.call_count == (2 if cause == "cancel" else 1)


def test_pdf_fallback_keeps_unicode_pairs_and_rejects_dangling_units(monkeypatch, tmp_path):
    doc = MagicMock()
    doc.__len__.return_value = 1
    page = doc.__getitem__.return_value
    page.get_rotation.return_value = 0
    page.get_objects.return_value = []
    text = page.get_textpage.return_value
    raw = [0, 0xD840, 0xDC00, 0xD840, ord("甲"), 0xDC00, 0xD840]
    text.count_chars.return_value = len(raw)
    text.get_text_range.return_value = "𠀀甲"
    monkeypatch.setattr(pdf_parser.pdfium, "PdfDocument", lambda path: doc)
    monkeypatch.setattr(pdf_parser, "_visible_page_box", lambda p: (0, 0, 100, 200))
    monkeypatch.setattr(pdf_parser.pdfium_c, "FPDFText_GetUnicode", lambda p, i: raw[i])
    monkeypatch.setattr(pdf_parser, "_char_box_safe", lambda p, i: (i, 1, i + 1, 2))
    result = pdf_parser._extract_chars_and_images_locked(tmp_path / "fixture.pdf", 1)
    assert result[2] == [("𠀀", (1, 1, 3, 2)), ("甲", (4, 1, 5, 2))]
    for resource in (text, page, doc):
        resource.close.assert_called_once()


def test_cache_close_during_download_releases_final_lock(tmp_path):
    started, finish = Event(), Event()
    files = Mock()

    def download(key, path):
        started.set()
        assert finish.wait(5)
        path.write_bytes(b"pdf")

    files.download_file.side_effect = download
    cache = pdf_cache.PdfDiskCache(files, root_dir=tmp_path)
    args = uuid4(), uuid4(), "a" * 64, "file"

    def read():
        with cache.acquire(*args) as p:
            return p.read_bytes()

    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(read)
        try:
            assert started.wait(5)
            cache.close()
            with pytest.raises(RuntimeError):
                read()
        finally:
            finish.set()
        assert task.result(timeout=5) == b"pdf"
    cache.close()
    assert not cache.cache_dir.exists()
    assert not list(cache.cache_dir.parent.iterdir())


def test_cache_transient_unlink_failure_can_be_retried_on_close(tmp_path, monkeypatch):
    files = Mock()
    files.download_file.side_effect = lambda key, path: path.write_bytes(b"pdf")
    cache = pdf_cache.PdfDiskCache(files, root_dir=tmp_path)
    with cache.acquire(uuid4(), uuid4(), "b" * 64, "file") as path:
        assert path.exists()
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "unlink", Mock(side_effect=PermissionError()))
        with pytest.raises(PermissionError):
            cache.close()
    cache.close()
    assert not cache.cache_dir.exists() and not list(cache.cache_dir.parent.iterdir())


def test_cache_failed_eviction_does_not_pin_unopened_download(tmp_path, monkeypatch):
    files = Mock()
    files.download_file.side_effect = lambda key, path: path.write_bytes(b"x" * 600)
    cache = pdf_cache.PdfDiskCache(files, root_dir=tmp_path, max_bytes=1024)
    tenant, project = uuid4(), uuid4()
    with cache.acquire(tenant, uuid4(), "a" * 64, "first", project) as path:
        assert path.exists()
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "unlink", Mock(side_effect=PermissionError()))
        with pytest.raises(PermissionError), cache.acquire(tenant, uuid4(), "b" * 64, "second", project):
            pytest.fail("淘汰失败时不应交付新文件")
    try:
        assert cache.evict_project(tenant, project)["remaining"] == 0
    finally:
        cache.close()
    assert not list(cache.cache_dir.parent.iterdir())


@pytest.mark.parametrize("finish", ["length", "content_filter", "tool_calls", "function_call"])
def test_nonfinal_responses_never_count_as_valid_json(config, finish):
    model = FakeModelClient(config, "{}", finish_reason=finish, prompt_tokens=10)
    with pytest.raises(ModelOutputError) as exc:
        model.call(ModelRequest("a", "system", "user"))
    assert exc.value.cost_cny == Decimal(".010")


@pytest.mark.parametrize("body", ['{"value":1e999}', '{"value":-1e999}', '{"nested":[NaN]}'])
def test_nonfinite_json_fails_without_a_response_model(config, body):
    with pytest.raises(ModelOutputError):
        FakeModelClient(config, body).call(ModelRequest("a", "system", "user"))


@pytest.mark.parametrize("choices", [[], [None], [{"index": 0, "message": None}]])
def test_missing_message_retains_billed_usage(config, choices):
    data = {"choices": choices, "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    with closing(OpenAICompatibleModelClient(config, http_client=httpx.Client(transport=transport))) as model:
        with pytest.raises(ModelOutputError) as exc:
            model.call(ModelRequest("a", "system", "user"))
    assert exc.value.cost_cny == Decimal(".011")


def test_embedding_timeout_does_not_hold_tenant_slot(config):
    config.llm_tenant_max_concurrency = 1
    config.embedding_timeout_seconds = 3
    calls = []

    def response(req):
        calls.append(req.extensions["timeout"]["read"])
        if len(calls) == 1:
            raise httpx.ReadTimeout("timeout", request=req)
        return httpx.Response(200, json={"data": [{"embedding": [1.5], "index": 0}]})

    with closing(OpenAICompatibleEmbeddingClient(
        config, http_client=httpx.Client(transport=httpx.MockTransport(response)),
    )) as model:
        with pytest.raises(ModelTransientError):
            model.embed(["one"], tenant_id="a")
        assert not model._limiter._total
        assert model.embed(["two"], tenant_id="a") == [[1.5]]
    assert calls == [3, 3]


@pytest.mark.parametrize("client", [OpenAICompatibleEmbeddingClient, OpenAICompatibleModelClient])
def test_client_initialization_error_is_classified(config, monkeypatch, client):
    monkeypatch.setattr("bid_precheck.llm_client.openai.OpenAI", Mock(side_effect=ValueError()))
    with pytest.raises(ModelConfigError):
        client(config)


@pytest.mark.parametrize("when", ["waiting", "backoff"])
def test_cancellation_prevents_late_model_calls(config, when):
    limiter = ConcurrencyLimiter(1, 1)
    stop, started = Event(), Event()
    calls = []

    def generate(req):
        calls.append(req.purpose)
        if len(calls) == 1:
            raise ModelTransientError()
        return "{}"

    def cancelled():
        started.set()
        return stop.is_set()

    request = ModelRequest("a", "system", "user", should_stop=cancelled)
    model = FakeModelClient(config, generate, limiter=limiter, sleep=lambda seconds: stop.set())
    if when == "waiting":
        with ThreadPoolExecutor(1) as pool:
            with limiter.acquire("a"):
                task = pool.submit(model.call, request)
                assert started.wait(3)
                stop.set()
                with pytest.raises(CancelledError):
                    task.result(timeout=3)
        assert not calls
    else:
        with pytest.raises(CancelledError):
            model.call(request)
        assert len(calls) == 1
    assert not limiter._total


def test_cancelled_scan_does_not_send_retry_after_backoff(config):
    from bid_precheck.stage3_segment_scan import scan_bid_segments

    stopped = Event()
    calls = []

    def reply(request):
        calls.append(request.purpose)
        if len(calls) == 1:
            raise ModelTransientError()
        return '{"matches":[]}'

    model = FakeModelClient(config, reply, sleep=lambda delay: stopped.set())
    with pytest.raises(CancelledError):
        scan_bid_segments([{"page_no": 1, "text": "标题"}], [{"id": 1, "summary": "示例"}],
                          tenant_id="a", model_client=model, should_stop=stopped.is_set)
    assert calls == ["stage3_segment_scan"]


@pytest.mark.parametrize("route", ["extract", "review", "quote", "image"])
def test_cancellation_propagates_through_model_retry(config, route, tmp_path, monkeypatch):
    from bid_precheck import quote_engine, stage1_extractor, stage3_reviewer, vlm_parser

    stop = Event()
    reply = Mock(side_effect=ModelTransientError())
    model = FakeModelClient(config, reply, sleep=lambda delay: stop.set())
    page = {"document_id": uuid4(), "page_no": 1, "extracted_text": "开标一览表", "page_content_sha256": "a" * 64}
    cp = {"id": uuid4(), "lineage_id": uuid4(), "summary": "证书须有效", "severity": "red", "content_hash": "b" * 64}
    args = {"tenant_id": "t", "model_client": model, "should_stop": stop.is_set}
    with pytest.raises(stage1_extractor.ExtractionStopped if route == "extract" else CancelledError):
        if route == "extract":
            tender = stage1_extractor.TenderPageInput(uuid4(), "sample.pdf", 1, "投标邀请", "ok")
            stage1_extractor.extract_tender_documents([tender], **args)
        elif route == "review":
            stage3_reviewer.review_single_checkpoint(cp, [page], **args)
        elif route == "quote":
            quote_engine.extract_and_evaluate_quotes([page], [], **args)
        else:
            monkeypatch.setattr(vlm_parser, "render_pdf_page_rgb", lambda *a, **kw: Image.new("RGB", (2, 2)))
            vlm_parser.parse_page_with_vlm(tmp_path / "sample.pdf", 1, tenant_id="t", vlm_client=model,
                                          should_stop=stop.is_set)
    reply.assert_called_once()
    assert not model._limiter._total


@pytest.mark.parametrize("client", [OpenAICompatibleEmbeddingClient, OpenAICompatibleModelClient])
@pytest.mark.parametrize("cause,expected", [(ValueError, ModelOutputError), (RuntimeError, ModelPermanentError)])
def test_malformed_and_unexpected_sdk_errors_release_capacity(config, monkeypatch, client, cause, expected):
    with closing(client(config, http_client=httpx.Client(transport=httpx.MockTransport(Mock())))) as adapter:
        backend = adapter._client
        endpoint = backend.embeddings if client is OpenAICompatibleEmbeddingClient else (
            backend.chat.completions.with_raw_response
        )
        send = Mock(side_effect=cause("private details"))
        monkeypatch.setattr(endpoint, "create", send)
        with pytest.raises(expected) as error:
            if client is OpenAICompatibleEmbeddingClient:
                adapter.embed(["example"], tenant_id="a")
            else:
                adapter.call(ModelRequest("a", "system", "user"))
        assert "private details" not in str(error.value)
        assert not adapter._limiter._total
        send.assert_called_once()


@pytest.mark.parametrize("failure", ["cache_setup", "cancelled", "cache_close"])
def test_standalone_tender_releases_only_its_own_clients(config, monkeypatch, failure):
    from bid_precheck import tender_worker

    local_storage, cache = Mock(), Mock()
    monkeypatch.setattr(tender_worker, "Settings", lambda: config)
    monkeypatch.setattr(storage, "ObjectStorage", Mock(return_value=local_storage))
    make_cache = Mock(return_value=cache)
    monkeypatch.setattr(pdf_cache, "PdfDiskCache", make_cache)
    task = TenderExecution(worker.ReviewWorker(Mock()), uuid4(), uuid4())
    task.job = {"batch_id": uuid4(), "project_id": uuid4()}
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [{"parse_status": "pending"}]
    monkeypatch.setattr(task, "_active_tx", lambda: nullcontext(conn))
    task.stopped.set()
    if failure == "cache_setup":
        make_cache.side_effect = OSError()
    if failure == "cache_close":
        cache.close.side_effect = OSError()
    with pytest.raises(tender_worker.ExtractionStopped if failure == "cancelled" else OSError):
        task._pages()
    local_storage.close.assert_called_once_with()
    assert cache.close.call_count == int(failure != "cache_setup")


def test_cancelled_page_stops_waiting_without_interrupting_shared_download(config, tmp_path, monkeypatch):
    started, release, waiting, stopped = Event(), Event(), Event(), Event()
    store = Mock()

    def download(key, path):
        started.set()
        assert release.wait(5)
        path.write_bytes(b"complete")

    class SharedEvent(Event):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    state = pdf_cache._InflightState
    monkeypatch.setattr(pdf_cache, "_InflightState", lambda **kw: state(event=SharedEvent(), **kw))

    tenant, document, digest = uuid4(), uuid4(), "f" * 64
    store.download_file.side_effect = download
    ctx = SimpleNamespace(tenant_id=tenant, should_stop=stopped.is_set, page=dict(
        document_id=document, sha256=digest, storage_path="private", page_no=1,
    ))
    with closing(pdf_cache.PdfDiskCache(store, cache_dir=tmp_path / "cache")) as cache:
        def hold():
            with cache.acquire(tenant, document, digest, "private") as path:
                return path.read_bytes()

        with ThreadPoolExecutor(2) as pool:
            leader = pool.submit(hold)
            try:
                assert started.wait(3)
                follower = pool.submit(pdf_parser.make_native_parse_handler(store, cache, config), ctx)
                assert waiting.wait(3)
                stopped.set()
                with pytest.raises(CancelledError):
                    follower.result(2)
                assert not leader.done()
            finally:
                release.set()
            assert leader.result(3) == b"complete"
            assert hold() == b"complete"
    store.download_file.assert_called_once()


def test_embedding_cancel_stops_between_page_batches(config):
    import json

    config.stage3_full_bid_prefix_enabled = False
    stopped = Event()
    ctx = SimpleNamespace(tenant_id=uuid4(), project_id=uuid4(), bid_batch_id=uuid4(),
                          should_stop=stopped.is_set, prepared_pages=[])
    conn, db = Mock(), Mock()
    db.tenant_tx.return_value = nullcontext(conn)
    conn.execute.return_value.fetchall.return_value = [
        {"document_id": uuid4(), "page_no": 1, "extracted_text": "文件内容" * 1600},
    ]
    calls = []

    def respond(req):
        texts = json.loads(req.content)["input"]
        calls.append(len(texts))
        stopped.set()
        return httpx.Response(200, json={"data": [{"embedding": [1.0], "index": i} for i in range(len(texts))]})

    with closing(OpenAICompatibleEmbeddingClient(
        config, http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )) as client:
        handler = worker.make_stage3_handlers(db, None, None, config, model_client=None, embedding_client=client)
        with pytest.raises(CancelledError):
            handler.prepare_run(ctx)
        assert calls == [10] and not ctx.prepared_pages
        assert not client._limiter._total


@pytest.mark.parametrize("route", ["extract", "scan"])
def test_failure_stops_waiting_sibling_retry_and_preserves_original_error(config, route):
    from time import monotonic, sleep

    from bid_precheck import stage1_extractor, stage3_segment_scan

    pair = Barrier(2, timeout=4)
    retries, calls = [], []

    def generate(request):
        if request.user_prompt == "warmup":
            return '{"matches":[]}'
        calls.append(request.purpose)
        if len(calls) <= 2:
            pair.wait()
            if request.user_prompt == "fail" or 'gid="G001"' in request.user_prompt:
                raise ValueError("rejected")
            retries.append(request.should_stop)
            raise ModelTransientError()
        return '{"matches":[]}'

    def backoff(_seconds):
        deadline = monotonic() + 2
        while retries[0] and not retries[0]() and monotonic() < deadline:
            sleep(0.005)

    client = FakeModelClient(config, generate, sleep=backoff)
    with pytest.raises(ModelPermanentError):
        if route == "scan":
            stage3_segment_scan.scan_bid_segments(
                [{"page_no": i, "text": "段落"} for i in (1, 2)], [{"id": 1, "summary": "示例"}],
                tenant_id="t", model_client=client, max_pages=1, max_workers=2,
            )
        else:
            run = stage1_extractor._SegmentRun("t", client, lambda: False, None, None)
            list(run.outputs([[SimpleNamespace(key=k)] for k in ["warmup", "fail", "retry"]],
                             2, "system", lambda segment: segment[0].key, stage3_segment_scan.SegmentScanOutput, "test"))
    assert len(calls) == 2 and len(retries) == 1
    assert not client._limiter._total


def test_vector_queue_cancellation_releases_waiter_before_slot_is_free(config, monkeypatch):
    config.llm_tenant_max_concurrency = 1
    cancelled, waiting = Event(), Event()

    def should_stop():
        waiting.set()
        return cancelled.is_set()

    with closing(OpenAICompatibleEmbeddingClient(config)) as client, ThreadPoolExecutor(1) as pool:
        send = Mock()
        monkeypatch.setattr(client, "_send", send)
        with client._limiter.acquire("same"):
            future = pool.submit(client.embed, ["示例"], tenant_id="same", should_stop=should_stop)
            assert waiting.wait(3)
            cancelled.set()
            with pytest.raises(CancelledError):
                future.result(2)
        send.assert_not_called()
        assert not client._limiter._total


@pytest.mark.parametrize("value", ["", "   ", "……", "★", "项目要求"])
def test_empty_or_non_discriminating_query_does_not_pad_with_unrelated_pages(value):
    from bid_precheck.bm25_retrieval import BM25BidIndex, chunk_bid_pages_contextual

    index = BM25BidIndex(chunk_bid_pages_contextual([{"page_no": 1, "text": "电池寿命"}]))
    assert index.search_pages(value, top_k=20) == []


def test_retrieval_headers_and_equal_scores_remain_stable_across_document_orders():
    from bid_precheck.bm25_retrieval import BM25BidIndex, chunk_bid_pages_contextual, is_toc_page

    assert is_toc_page("一、交付……1\n二、维护……2\n三、验收……3")
    assert is_toc_page("\n".join(f"{i}、章节名称" for i in range(1, 7)))
    assert not is_toc_page("样本投标文件\n第 1 页 共 3 页")
    pages = [
        {"document_id": doc, "page_no": number, "text": text}
        for doc in ("b", "a") for number, text in (
            (1, "样本投标文件\n第 1 页 共 3 页"),
            (2, "引言\n第一部分 清单\n序号 货物规格 交付时间"),
            (3, "电池寿命"),
        )
    ]
    for order in (pages, list(reversed(pages))):
        chunks = chunk_bid_pages_contextual(order)
        assert all(c.page_no != 1 and "第一部分" in c.prefix for c in chunks)
        assert all("表头: 序号" in c.prefix for c in chunks if c.page_no == 3)
        results = BM25BidIndex(chunks).search_pages("电池寿命")
        assert [key for key, _, _ in results] == [("a", 3), ("b", 3)]


def test_invalid_retrieval_inputs_never_query_or_embed_in_transaction():
    from psycopg.pq import TransactionStatus

    from bid_precheck import retrieval, stage3_segment_scan

    conn, client = Mock(), Mock()
    base = dict(tenant_id=uuid4(), project_id=uuid4())
    query = dict(**base, bid_batch_id=uuid4())
    conn.info.transaction_status = TransactionStatus.INTRANS
    with pytest.raises(ValueError, match="事务外"):
        retrieval.upsert_page_chunks(conn, **base, document_id=uuid4(), page_no=1, extracted_text="测试",
                                     embedding_client=client)
    assert retrieval.retrieve_candidate_pages(conn, **query, query_text="   ") == []
    assert retrieval.retrieve_candidate_pages(conn, **query, query_text="标准", top_k=0) == []
    assert retrieval.retrieve_vector_pages(conn, **query, query_embedding=[], embedding_model="local") == []
    conn.execute.assert_not_called()
    client.embed.assert_not_called()
    for limit in (0, -1):
        with pytest.raises(ValueError):
            stage3_segment_scan.segment_pages([], max_chars=limit)
        with pytest.raises(ValueError):
            stage3_segment_scan.batch_queries([], batch_size=limit)


def test_network_error_closes_incomplete_download(config, monkeypatch, tmp_path):
    s3 = Mock()
    monkeypatch.setattr(storage.boto3, "client", Mock(return_value=s3))
    s3.download_fileobj.side_effect = TimeoutError
    with closing(storage.ObjectStorage(config)) as files, pytest.raises(TimeoutError):
        files.download_file("private", tmp_path / "partial")
    assert not list(tmp_path.iterdir())
    s3.close.assert_called_once()
