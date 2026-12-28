"""跨数据库、后台任务和本机运维脚本的失败路径。"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import psycopg
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from bid_precheck import purge
from bid_precheck.llm_client import FakeModelClient, ModelConfigError, ModelPermanentError, ModelTransientError
from bid_precheck.routes import documents
from bid_precheck.worker import JobHandlers, JobPermanentError, ParsedPageResult, ReviewWorker, make_stage3_handlers
from scripts import manage_users, seed_dev, verify_s3

from .conftest import login
from .test_f2_upload import make_pdf, new_batch, new_project, put
from .test_f3_worker import _drain, _review_fixture


@pytest.mark.parametrize("project", ["", "separate-stack"])
def test_db_verification_uses_selected_compose_network(tmp_path, project):
    folder = tmp_path / "scripts"
    folder.mkdir()
    script = folder / "verify_db.sh"
    script.write_bytes((Path(__file__).resolve().parents[1] / "scripts" / script.name).read_bytes())
    (tmp_path / ".env").write_text("APP_WEB_PASSWORD=test\nAPP_WORKER_PASSWORD=test\n")
    log = tmp_path / "networks"
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/bash\n'
        'if [[ "$1" == run ]]; then\n'
        '  while [[ $# -gt 0 && "$1" != --network ]]; do shift; done\n'
        '  echo "$2" >> "$NETWORK_LOG"\n'
        'fi\n'
    )
    docker.chmod(0o700)
    env = {"PATH": str(tmp_path) + os.pathsep + os.defpath, "NETWORK_LOG": str(log),
           "COMPOSE_PROJECT_NAME": project}
    result = subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=10, check=False)
    assert result.returncode == 1  # 替身不返回查询结果，不得误报验证通过。
    networks = log.read_text().splitlines()
    assert networks and set(networks) == {f"{project or 'bid-precheck'}_default"}


@pytest.mark.parametrize("error,attempts", [
    (ModelPermanentError, 1), (ModelConfigError, 1), (ModelTransientError, 3),
])
def test_model_failure_is_recorded_and_only_transient_is_retried(client, data, superuser, worker_db, error, attempts):
    project, _, payload = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{project}/review-runs", json=payload).json()["id"]
    check = Mock(side_effect=error("upstream"))
    _drain(ReviewWorker(worker_db, handlers=JobHandlers(check_checkpoint=check)))
    assert check.call_count == attempts
    job = superuser.execute(
        "SELECT status, attempt_count FROM app.review_jobs WHERE run_id=%s AND job_type='check_checkpoint'", (run,),
    ).fetchone()
    assert job == {"status": "failed", "attempt_count": attempts}
    assert superuser.execute(
        "SELECT count(*) AS n FROM app.review_findings WHERE run_id=%s "
        "AND finding_type='check_failed' AND level='red' AND checkpoint_id IS NOT NULL", (run,),
    ).fetchone()["n"] == 1
    assert client.get(f"/api/review-runs/{run}").json()["status"] == "completed"


def test_prepare_timeout_requeues_then_completes(client, data, superuser, worker_db, monkeypatch):
    project, _, payload = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{project}/review-runs", json=payload).json()["id"]
    worker = ReviewWorker(worker_db, handlers=JobHandlers())
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_prepare_job_tx", Mock(side_effect=TimeoutError()))
        assert worker.run_once()
    assert superuser.execute(
        "SELECT status, attempt_count FROM app.review_jobs WHERE run_id=%s AND job_type='prepare_run'", (run,),
    ).fetchone() == {"status": "pending", "attempt_count": 1}
    _drain(worker)
    assert client.get(f"/api/review-runs/{run}").json()["status"] == "completed"


def test_locked_queue_can_be_empty_before_run_finishes(client, data, superuser, worker_db, monkeypatch):
    project, _, payload = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{project}/review-runs", json=payload).json()["id"]
    worker = ReviewWorker(worker_db, handlers=JobHandlers())
    run_once = worker.run_once
    skipped = []

    def step():
        if skipped:
            return run_once()
        with superuser.transaction():
            row = superuser.execute(
                "SELECT status FROM app.review_jobs WHERE run_id=%s FOR UPDATE", (run,),
            ).fetchone()
            assert row["status"] == "pending"
            skipped.append(run_once())
            return skipped[0]

    def completed():
        return client.get(f"/api/review-runs/{run}").json()["status"] == "completed"

    monkeypatch.setattr(worker, "run_once", step)
    _drain(worker, until=completed)
    assert skipped == [False]
    assert completed()


def test_short_pool_closes_on_startup_failure(monkeypatch):
    database = Mock()
    database.open.side_effect = TimeoutError()
    monkeypatch.setattr(purge, "Database", Mock(return_value=database))
    with pytest.raises(TimeoutError), purge._short_pool("db"):
        pytest.fail("不应返回未连通的连接池")
    database.close.assert_called_once()


@pytest.mark.parametrize("error", [
    psycopg.errors.ForeignKeyViolation, psycopg.errors.UniqueViolation, psycopg.OperationalError,
    EOFError, KeyboardInterrupt,
])
def test_admin_cli_consistent_failure_exit(monkeypatch, error, capsys):
    monkeypatch.setattr(sys, "argv", ["admin", "reset-password", "--email", "member@example.org"])
    monkeypatch.setattr(manage_users, "read_hash", Mock(return_value="test"))
    monkeypatch.setattr(manage_users, "connection_info", Mock(return_value="db"))
    monkeypatch.setattr(manage_users.psycopg, "connect", Mock(side_effect=error()))
    assert manage_users.main() == 1
    output = capsys.readouterr()
    assert not output.out and output.err


@pytest.mark.parametrize("command", ["create-tenant", "create-user", "reset-password"])
def test_cli_writes_credentials_within_account_transaction(monkeypatch, command, capsys):
    tenant, user = uuid4(), uuid4()
    args = ["admin", command, "--email", "member@example.org"]
    if command != "reset-password":
        args.extend(["--display-name", "示例"])
    if command == "create-tenant":
        args.extend(["--name", "示例公司"])
    if command == "create-user":
        args.extend(["--tenant-id", str(tenant)])
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(manage_users.getpass, "getpass", Mock(return_value="test-value"))
    monkeypatch.setattr(manage_users, "hash_password", Mock(return_value="digest"))
    monkeypatch.setattr(manage_users, "dotenv_values", Mock(return_value={}))
    monkeypatch.setenv("DATABASE_URL", "test")
    connect = MagicMock()
    monkeypatch.setattr(manage_users.psycopg, "connect", connect)
    conn = connect.return_value.__enter__.return_value
    cursor = conn.execute.return_value
    cursor.fetchall.return_value = [dict(tenant_id=tenant, id=user)]
    cursor.fetchone.side_effect = ([dict(id=tenant)] if command == "create-tenant" else []) + [dict(id=user)]
    assert manage_users.main() == 0
    assert json.loads(capsys.readouterr().out) == dict(tenant_id=str(tenant), user_id=str(user))
    sql = [call.args[0] for call in conn.execute.call_args_list]
    assert sum("auth_upsert_credential" in s for s in sql) == 1
    assert sum("auth_revoke_user_sessions" in s for s in sql) == int(command == "reset-password")


def test_admin_cli_missing_config_and_ambiguous_user(monkeypatch):
    monkeypatch.setattr(manage_users, "dotenv_values", Mock(return_value={}))
    for key in ("DATABASE_URL", "POSTGRES_PASSWORD", "TEST_INPUT_MISSING"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError):
        manage_users.connection_info()
    monkeypatch.setenv("POSTGRES_PASSWORD", "stub")
    monkeypatch.setenv("DB_PORT", "5432")
    assert "user=postgres" in manage_users.connection_info()
    with pytest.raises(ValueError):
        manage_users.read_hash(SimpleNamespace(password=None, password_env="TEST_INPUT_MISSING"))
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = [{}, {}]
    with pytest.raises(ValueError):
        manage_users.execute(db, SimpleNamespace(command="reset-password"), "member@example.org", "test")
    assert db.execute.call_count == 1


@pytest.mark.parametrize("env,host,expected", [
    ("prod", "localhost", 1), ("dev", "example.org", 1), ("dev", "localhost", 0),
])
def test_seed_only_uses_local_development_database(monkeypatch, tmp_path, env, host, expected):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(dict(users=[{}], tenants=[{}], projects=[])))
    (tmp_path / ".env").write_text("# fixture\nPOSTGRES_PASSWORD=stub\n")
    cfg = SimpleNamespace(app_env=env, db_host=host, db_port=5432, db_name="test", dev_identities_file=path)
    monkeypatch.setattr(seed_dev, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(seed_dev, "Settings", lambda: cfg)
    monkeypatch.setenv("DEV_SEED_PASSWORD", "test-value")
    monkeypatch.setattr(seed_dev, "hash_password", Mock(return_value="digest"))
    monkeypatch.setattr(seed_dev.psycopg, "connect", MagicMock())
    seed = Mock()
    monkeypatch.setattr(seed_dev, "seed", seed)
    assert seed_dev.main() == expected
    assert seed_dev.psycopg.connect.call_count == seed.call_count == 1 - expected


@pytest.mark.parametrize("error,expected", [("AccessDenied", 0), ("InternalError", 1), (None, 1)])
def test_storage_check_rejects_unexpected_backend_errors(monkeypatch, error, expected):
    client, other = MagicMock(), MagicMock()
    monkeypatch.setattr(verify_s3.boto3, "client", Mock(side_effect=[client, other]))
    monkeypatch.setattr(verify_s3, "load_env", lambda: dict(S3_ACCESS_KEY="test", S3_SECRET_KEY="test", S3_BUCKET="t"))
    monkeypatch.setattr(verify_s3, "fetch", Mock(side_effect=[200, 403, 403]))
    monkeypatch.setattr(verify_s3.time, "sleep", Mock())
    client.list_buckets.return_value = dict(Buckets=[dict(Name="t")])
    client.get_object.return_value["Body"].__enter__.return_value.read.return_value = "本地 S3 连通性测试 · 演示数据".encode()
    client.list_objects_v2.return_value = dict(KeyCount=1)
    client.generate_presigned_url.return_value = "https://example.org/object?demo"
    if error:
        other.get_object.side_effect = ClientError(
            {"Error": {"Code": error}, "ResponseMetadata": {"HTTPStatusCode": 403 if not expected else 500}},
            "GetObject",
        )
    assert verify_s3.main() == expected
    assert verify_s3.fetch.call_count == 3
    assert client.delete_object.call_args.kwargs["Key"] == client.put_object.call_args.kwargs["Key"]
    client.close.assert_called_once()
    other.close.assert_called_once()


@pytest.mark.parametrize("operation", ["put_object", "get_object"])
def test_storage_check_cleans_up_unique_keys_on_failure(monkeypatch, operation):
    client = MagicMock()
    client.list_buckets.return_value = dict(Buckets=[dict(Name="t")])
    getattr(client, operation).side_effect = TimeoutError()
    monkeypatch.setattr(verify_s3.boto3, "client", Mock(return_value=client))
    monkeypatch.setattr(verify_s3, "load_env", lambda: dict(S3_ACCESS_KEY="test", S3_SECRET_KEY="test", S3_BUCKET="t"))
    for _ in range(2):
        with pytest.raises(TimeoutError):
            verify_s3.main()
    keys = [call.kwargs["Key"] for call in client.put_object.call_args_list]
    assert len(set(keys)) == 2
    assert [call.kwargs["Key"] for call in client.delete_object.call_args_list] == keys


@pytest.mark.parametrize("outcome", ["stored", "conflict", "timeout", "cleanup_error"])
def test_upload_preserves_outcome_and_reclaims_orphan_even_if_temp_cleanup_fails(
    tmp_path, monkeypatch, caplog, outcome,
):
    async def chunks():
        yield b"sample"

    request, storage = Mock(), Mock()
    request.headers = {}
    request.stream = chunks
    request.app.state.settings.upload_max_bytes = 10
    request.app.state.storage = storage
    request.app.state.db = MagicMock()
    monkeypatch.setattr(documents, "tempfile", SimpleNamespace(mkstemp=partial(tempfile.mkstemp, dir=tmp_path)))
    monkeypatch.setattr(documents, "_precheck", Mock(return_value={"project_id": uuid4()}))
    monkeypatch.setattr(documents, "inspect_pdf", Mock(return_value=1))
    insert = Mock(return_value={"page_count": 1})
    monkeypatch.setattr(documents, "_insert_locked", insert)
    if outcome == "timeout":
        storage.put_file.side_effect = TimeoutError("no reply")
    elif outcome != "stored":
        insert.side_effect = HTTPException(409, "文件冲突")
    if outcome == "cleanup_error":
        storage.delete.side_effect = TimeoutError("storage details")
    unlink = Path.unlink

    def deny_temp_unlink(path, *args, **kwargs):
        if path.parent == tmp_path:
            raise PermissionError("private filename")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_temp_unlink)
        upload = documents.upload_document(uuid4(), request, SimpleNamespace(tenant_id=uuid4()), "file.pdf")
        if outcome == "stored":
            assert asyncio.run(upload) == {"page_count": 1}
            storage.delete.assert_not_called()
        else:
            if outcome == "timeout":
                with pytest.raises(TimeoutError, match="no reply"):
                    asyncio.run(upload)
                insert.assert_not_called()
            else:
                with pytest.raises(HTTPException) as conflict:
                    asyncio.run(upload)
                assert conflict.value.status_code == 409
            storage.delete.assert_called_once_with(storage.put_file.call_args.args[0])
    assert "PermissionError" in caplog.text and "private filename" not in caplog.text
    assert "storage details" not in caplog.text
    for path in tmp_path.iterdir():
        path.unlink()


def test_storage_probe_config_reads_only_its_local_file(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_s3, "__file__", str(tmp_path / "scripts" / "verify_s3.py"))
    (tmp_path / ".env").write_text("# comment\n\n  S3_BUCKET = sample \nEXTRA=a=b\n")
    assert verify_s3.load_env() == {"S3_BUCKET": "sample", "EXTRA": "a=b"}


@pytest.mark.parametrize("code", [200, 401, 403, 500])
def test_storage_probe_closes_response_and_limits_read_time(monkeypatch, code):
    from io import BytesIO
    from urllib.error import HTTPError

    body = BytesIO(b"response")
    url = "https://example.org"
    body.status = code
    opening = Mock(return_value=body)
    if code != 200:
        opening.side_effect = HTTPError(url, code, "test", {}, body)
    monkeypatch.setattr(verify_s3.urllib.request, "urlopen", opening)
    assert verify_s3.fetch(url) == code
    assert body.closed
    opening.assert_called_once_with(url, timeout=10)


@pytest.mark.parametrize("change", ["add", "remove", "replace", "duplicate", "empty"])
def test_seal_checks_the_confirmed_document_ids_under_the_batch_lock(client, change):
    login(client, "a_biz")
    project = new_project(client)["id"]
    batch = new_batch(client, project)["id"]
    seal = f"/api/batches/{batch}/seal"

    def upload(name):
        result = put(client, batch, make_pdf(), name)
        assert result.status_code == 201
        return result.json()["id"]

    a, b = upload("a.pdf"), upload("b.pdf")
    approved = current = [a, b]
    if change in {"remove", "replace"}:
        assert client.delete(f"/api/documents/{b}").status_code == 200
        current = [a]
    if change in {"add", "replace"}:
        current = [*current, upload("b.pdf" if change == "replace" else "c.pdf")]
    if change == "duplicate":
        approved = [a, a, b]
    if change == "empty":
        approved = []

    conflict = client.post(seal, json={"expected_document_ids": approved})
    assert conflict.status_code == 409 and "清单" in conflict.json()["detail"]
    saved = client.get(f"/api/projects/{project}/batches").json()[0]
    assert saved["status"] == "uploading" and {d["id"] for d in saved["documents"]} == set(current)
    # 展示顺序不影响确认，重复编号不可代替其他文件。
    confirmed = client.post(seal, json={"expected_document_ids": current[::-1]})
    assert confirmed.status_code == 200 and confirmed.json() == {"id": batch, "status": "sealed"}


def test_seal_uses_latest_committed_files_if_an_upload_finishes_during_confirmation(client, monkeypatch):
    login(client, "a_tech")
    batch = new_batch(client, new_project(client)["id"])["id"]
    first = put(client, batch, make_pdf(), "first.pdf").json()["id"]
    seal = f"/api/batches/{batch}/seal"
    waiting, proceed = Event(), Event()
    load = documents.load_batch

    def before_lock(*args, **kwargs):
        if kwargs.get("lock") and not waiting.is_set():
            waiting.set()
            assert proceed.wait(10)
        return load(*args, **kwargs)

    monkeypatch.setattr(documents, "load_batch", before_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, seal, json={"expected_document_ids": [first]})
        try:
            assert waiting.wait(10)
            second = put(client, batch, make_pdf(), "second.pdf")
            assert second.status_code == 201
        finally:
            proceed.set()
        assert pending.result(timeout=10).status_code == 409
    approved = [first, second.json()["id"]]
    assert client.post(seal, json={"expected_document_ids": approved}).status_code == 200


@pytest.mark.parametrize("body", [{}, {"expected_document_ids": None}, {"expected_document_ids": ["invalid"]}])
def test_invalid_seal_confirmation_does_not_default_to_legacy_mode(client, body):
    login(client, "a_tech")
    batch = new_batch(client, new_project(client)["id"])["id"]
    assert put(client, batch, make_pdf()).status_code == 201
    seal = f"/api/batches/{batch}/seal"
    assert client.post(seal, json=body).status_code == 422
    assert client.post(seal).status_code == 200


@pytest.mark.parametrize("stage", ["prepare", "heartbeat", "success", "failure", "during_transaction"])
def test_expired_job_cannot_resume_before_a_new_worker_claims_it(client, data, superuser, worker_db, stage):
    project, _, payload = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{project}/review-runs", json=payload).json()["id"]
    worker = ReviewWorker(worker_db, worker_id="first", handlers=JobHandlers())
    assert worker.run_once()
    job, tenant = worker._dequeue_one()
    span = Mock()

    def expire():
        superuser.execute(
            "UPDATE app.review_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' "
            "WHERE id=%s AND status='leased'", (job,),
        )

    try:
        if stage != "prepare":
            ctx = worker._prepare_job_tx(tenant, job, span)
            assert str(ctx.run_id) == run and ctx.job_type == "parse_page"
            ctx.cost_cny = Decimal("1.25")
        if stage == "during_transaction":
            with worker_db.tenant_tx(tenant) as conn:
                # 先确定事务开始，再让租约到期，避免依赖本机与数据库的时钟差。
                tx_start = conn.execute("SELECT now() AS t").fetchone()["t"]
                due = superuser.execute(
                    "UPDATE app.review_jobs SET lease_expires_at=clock_timestamp() WHERE id=%s "
                    "RETURNING lease_expires_at", (job,),
                ).fetchone()["lease_expires_at"]
                assert due > tx_start
                assert worker._lock_live_job(conn, tenant, job) is None
        else:
            expire()
        if stage == "prepare":
            assert worker._prepare_job_tx(tenant, job, span) is None
        elif stage == "heartbeat":
            stop = Mock()
            stop.wait.side_effect = (False, True)
            worker._heartbeat_loop(ctx, stop)
            assert ctx.lease_lost_event.is_set() and ctx.should_stop()
        elif stage == "success":
            worker._finalize_job_tx(ctx, ParsedPageResult("native", "0" * 64), None, span)
        elif stage == "failure":
            worker._finalize_job_tx(ctx, None, JobPermanentError("failed"), span)
        assert superuser.execute(
            "SELECT status, attempt_count, lease_expires_at < clock_timestamp() AS expired "
            "FROM app.review_jobs WHERE id=%s", (job,),
        ).fetchone() == {"status": "leased", "attempt_count": 1, "expired": True}
        if stage not in {"heartbeat", "during_transaction"}:
            span.set.assert_any_call(lease_lost=True)
    finally:
        expire()
        _drain(ReviewWorker(worker_db, worker_id="next", handlers=JobHandlers()),
               until=lambda: client.get(f"/api/review-runs/{run}").json()["status"] == "completed")

    assert superuser.execute(
        "SELECT status, attempt_count FROM app.review_jobs WHERE id=%s", (job,),
    ).fetchone() == {"status": "succeeded", "attempt_count": 2}
    assert superuser.execute(
        "SELECT coalesce(cost_cny,0) AS cost FROM app.review_runs WHERE id=%s", (run,),
    ).fetchone()["cost"] == 0


def test_heartbeat_recovers_from_connection_error_and_signals_cancellation(caplog):
    worker = ReviewWorker(MagicMock())
    conn = MagicMock()
    worker.db.tenant_tx.side_effect = [TimeoutError("internal text"), conn]
    conn.__enter__.return_value.execute.return_value.fetchone.side_effect = [
        {"id": uuid4()}, {"cancel_requested_at": object()},
    ]
    ctx = SimpleNamespace(job_id=uuid4(), run_id=uuid4(), tenant_id=uuid4(), attempt_count=1,
                          lease_lost_event=Event(), cancel_event=Event())
    stop = Mock()
    stop.wait.side_effect = [False, False, True]
    worker._heartbeat_loop(ctx, stop)
    assert worker.db.tenant_tx.call_count == 2
    assert ctx.cancel_event.is_set() and not ctx.lease_lost_event.is_set()
    assert "心跳续租异常" in caplog.text and "internal text" not in caplog.text


def test_expired_vector_backfill_is_discarded_and_rebuilt_by_the_next_claim(
    client, data, superuser, worker_db, dev_settings,
):
    project, doc, payload = _review_fixture(client, data, superuser)
    run = client.post(f"/api/projects/{project}/review-runs", json=payload).json()["id"]
    expired = []
    sent = []

    def embed(texts, *, tenant_id):
        if not expired:
            changed = superuser.execute(
                "UPDATE app.review_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' "
                "WHERE tenant_id=%s AND run_id=%s AND status='leased' AND job_type='check_checkpoint' RETURNING id",
                (tenant_id, run),
            ).fetchall()
            expired.extend(row["id"] for row in changed)
        return [[1.0] + [0.0] * 2047 for _ in texts]

    def respond(request):
        sent.append(request.purpose)
        return json.dumps({"status": "pass", "diff_reason": "符合", "evidence_refs": []})

    settings = dev_settings.model_copy(update={
        "stage3_full_bid_prefix_enabled": True, "stage3_full_bid_max_chars": 2000,
        "stage3_batch_review_enabled": False, "stage3_llm_segment_scan_enabled": False,
        "stage3_red_pass_recheck_enabled": False, "stage3_vector_rrf_weight": 0.35,
    })
    handlers = make_stage3_handlers(
        worker_db, None, None, settings, model_client=FakeModelClient(settings, respond),
        embedding_client=SimpleNamespace(model_name="sample", embed=embed),
    )
    handlers.parse_page = lambda ctx: ParsedPageResult("native", "a" * 64, "资格要求和证明文件。" * 250, [])
    first = ReviewWorker(worker_db, worker_id="original", handlers=handlers)

    def chunk_count():
        return superuser.execute(
            "SELECT count(*) AS n FROM app.document_chunks WHERE document_id=%s AND embedding IS NOT NULL", (doc,),
        ).fetchone()["n"]

    for _ in range(6):
        assert first.run_once()
        if expired:
            break
    assert len(expired) == 1 and chunk_count() == 0 and not sent
    _drain(ReviewWorker(worker_db, worker_id="replacement", handlers=handlers),
           until=lambda: client.get(f"/api/review-runs/{run}").json()["status"] == "completed")
    assert chunk_count() > 1 and sent == ["stage3_checkpoint"]
    assert superuser.execute(
        "SELECT attempt_count, status FROM app.review_jobs WHERE id=%s", (expired[0],),
    ).fetchone() == {"attempt_count": 2, "status": "succeeded"}


@pytest.mark.parametrize("committed", [False, True])
def test_upload_does_not_delete_a_committed_file_when_transaction_reply_is_lost(
    client, superuser, monkeypatch, committed,
):
    login(client, "a_biz")
    project = new_project(client)["id"]
    batch = new_batch(client, project)["id"]
    storage = client.app.state.storage
    tx = client.app.state.db.tenant_tx
    write = documents.audit.write
    pdf = make_pdf()
    keys = []
    store = storage.put_file

    def remember(key, path):
        store(key, path)
        keys.append(key)

    def write_audit(*args, **kwargs):
        write(*args, **kwargs)
        if not committed:
            raise psycopg.OperationalError("interrupted before commit")

    @contextmanager
    def lose_reply(tenant):
        with tx(tenant) as conn:
            yield conn
        if keys:
            raise psycopg.OperationalError("interrupted after commit")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "put_file", remember)
        patch.setattr(documents.audit, "write", write_audit)
        patch.setattr(client.app.state.db, "tenant_tx", lose_reply)
        result = put(client, batch, pdf, "sample.pdf")
        assert result.status_code == 500

    (key,) = keys
    rows = superuser.execute(
        "SELECT storage_path FROM app.documents WHERE batch_id = %s", (batch,),
    ).fetchall()
    assert rows == ([{"storage_path": key}] if committed else [])
    if committed:
        response = storage.client.get_object(Bucket=storage.bucket, Key=key)
        with response["Body"] as stream:
            assert stream.read() == pdf
        assert put(client, batch, pdf, "sample.pdf").status_code == 409
    else:
        assert not storage.client.list_objects_v2(Bucket=storage.bucket, Prefix=key).get("Contents")
        assert put(client, batch, pdf, "sample.pdf").status_code == 201
