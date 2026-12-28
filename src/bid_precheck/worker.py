"""交标前检查与招标拆解共用后台槽位。分别回收过期任务，交替领活。
解析和模型请求在事务外执行，心跳续租，写回前核对租约。
"""

from __future__ import annotations

if __name__ == "__main__":
    # 避免 `python -m bid_precheck.worker` 以 __main__ 跑起来后，被 pdf_parser 二次导入生成两套类对象
    from bid_precheck.worker import main

    main()
    raise SystemExit(0)

import hashlib
import logging
import os
import signal
import socket
import threading
from collections import OrderedDict
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Callable, Literal, Protocol
from uuid import UUID

from psycopg import Connection, Error as PsycopgError
from psycopg.types.json import Jsonb

from .config import Settings
from .db import Database
from .llm_client import (
    ModelClient, ModelConfigError, ModelError, ModelOutputError, ModelPermanentError,
    OpenAICompatibleEmbeddingClient, OpenAICompatibleModelClient, embed_texts,
)
from .page_errors import public_page_error
from .tracing import log_sanitized_error, setup_trace_logging, span

logger = logging.getLogger(__name__)

CHECK_FAILED_REASON = "系统未完成核查，请人工核对"


class PageFastFail(Exception):
    """单页解析不可恢复失败（如坏页）：页面标 fast_fail，任务本身记 succeeded，不拖累其他页。"""

    def __init__(self, reason: str, *, parse_route: Literal["native", "vlm"] | None = None,
                 cost_cny: Decimal = Decimal(0)) -> None:
        self.cost_cny = cost_cny
        super().__init__(reason)
        self.reason = reason.strip() or "页面解析失败"
        self.parse_route = parse_route


class JobPermanentError(Exception):
    """业务明确不可重试的错误：直接判任务 failed 并生成对应兜底记录。"""


class WorkerPoolError(RuntimeError):
    """后台 Worker 线程池有线程异常或提前退出。"""


@dataclass(frozen=True)
class ParsedPageResult:
    parse_route: Literal["native", "vlm"]
    page_content_sha256: str
    extracted_text: str | None = None
    bbox_index_json: list | None = None
    cost_cny: Decimal = Decimal(0)


@dataclass(frozen=True)
class QuoteItemDraft:
    lot_code: str = "DEFAULT"
    source_table_type: Literal["bid_summary", "price_breakdown"] = "bid_summary"
    row_type: Literal["detail", "subtotal", "lot_total", "grand_total"] = "grand_total"
    bid_doc_id: UUID | None = None
    page_no: int = 1
    row_no: int | None = None
    item_name: str | None = None
    unit_price: Decimal | None = None
    quantity: Decimal | None = None
    line_total: Decimal | None = None
    amount_in_words: str | None = None
    confidence: Decimal | None = None
    extract_status: Literal["ok", "low_confidence", "failed"] = "ok"


@dataclass(frozen=True)
class FindingDraft:
    finding_type: Literal["compliance_gap", "quote_math", "ceiling_exceed", "fast_fail", "check_failed"]
    level: Literal["red", "yellow", "need_human"]
    diff_reason: str | None = None
    checkpoint_id: UUID | None = None
    checkpoint_lineage_id: UUID | None = None
    checkpoint_snapshot_text: str | None = None
    evidence_refs_json: list[dict] = field(default_factory=list)
    base_fingerprint: str | None = None


@dataclass(frozen=True)
class CheckpointReviewResult:
    findings: list[FindingDraft]
    cost_cny: Decimal = Decimal(0)
    review_trace: dict | None = None


@dataclass(frozen=True)
class QuoteReviewResult:
    items: list[QuoteItemDraft]
    findings: list[FindingDraft]
    cost_cny: Decimal = Decimal(0)


@dataclass
class JobContext:
    tenant_id: UUID
    run_id: UUID
    job_id: UUID
    job_type: str
    target_id: UUID
    attempt_count: int
    max_attempts: int
    bid_batch_id: UUID
    checkpoint_set_id: UUID
    is_drill: bool
    cancel_event: threading.Event
    lease_lost_event: threading.Event
    page: dict | None = None
    checkpoint: dict | None = None
    has_ceiling_limit: bool = False
    project_id: UUID | None = None
    cost_cny: Decimal = Decimal(0)
    prepared_pages: list[tuple[UUID, int, list]] = field(default_factory=list, repr=False)

    def should_stop(self) -> bool:
        return self.cancel_event.is_set() or self.lease_lost_event.is_set()


class PageParseContext(Protocol):
    """拆解和交标前检查共用的单页解析输入。"""

    tenant_id: UUID
    page: dict | None

    def should_stop(self) -> bool: ...


def fake_parse_page(ctx: PageParseContext) -> ParsedPageResult:
    """F3 假解析处理器：产出确定性指纹，不调 PDFium/模型（F4 替换此处）。"""
    assert ctx.page is not None
    digest = hashlib.sha256(f"stub:{ctx.page['document_id']}:{ctx.page['page_no']}".encode("utf-8")).hexdigest()
    return ParsedPageResult(
        parse_route="native",
        page_content_sha256=digest,
        extracted_text="",
        bbox_index_json=[],
    )


def unconfigured_check_checkpoint(ctx: JobContext):
    raise JobPermanentError("系统尚未配置合规核查模型，请联系管理员")


def unconfigured_check_quotes(ctx: JobContext):
    raise JobPermanentError("系统尚未配置合规核查模型，请联系管理员")


def fake_check_checkpoint(ctx: JobContext) -> list[FindingDraft]:
    """F3 假要点核查处理器：不调模型，返回空问题列表。"""
    return []


def fake_check_quotes(ctx: JobContext) -> tuple[list[QuoteItemDraft], list[FindingDraft]]:
    """F3 假报价核查处理器：有限价配置时诚实报系统未完成核查，不编造假报价金额。"""
    if ctx.has_ceiling_limit:
        return (
            [],
            [
                FindingDraft(
                    finding_type="check_failed",
                    level="red",
                    diff_reason=f"{CHECK_FAILED_REASON}（地基阶段尚未接入报价提取）",
                )
            ],
        )
    return ([], [])


@dataclass
class JobHandlers:
    parse_page: Callable[[PageParseContext], ParsedPageResult] = fake_parse_page
    check_checkpoint: Callable[[JobContext], list[FindingDraft] | CheckpointReviewResult] = fake_check_checkpoint
    check_quotes: Callable[[JobContext], tuple[list[QuoteItemDraft], list[FindingDraft]] | QuoteReviewResult] = fake_check_quotes
    prepare_run: Callable[[JobContext], None] | None = None


def _quote_requirement(conn, ctx):
    return conn.execute(
        "SELECT quote_requirement FROM app.checkpoint_sets WHERE tenant_id=%s AND id=%s",
        (ctx.tenant_id, ctx.checkpoint_set_id),
    ).fetchone()["quote_requirement"]


def default_worker_id(suffix: str | None = None) -> str:
    base = f"{socket.gethostname()}-{os.getpid()}"
    return f"{base}-{suffix}" if suffix else base


class ReviewWorker:
    """单工作槽位的任务执行器，支持单步 run_once() 确定性测试与长驻 run_forever()。"""

    def __init__(
        self,
        db: Database,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 300,
        heartbeat_seconds: float = 60.0,
        retry_base_delay: float = 0.0,
        retry_max_delay: float = 30.0,
        handlers: JobHandlers | None = None,
        tender_model_client: ModelClient | None = None,
        settings: Settings | None = None, storage=None, cache=None,
    ) -> None:
        if not worker_id or not worker_id.strip():
            worker_id = default_worker_id()
        if not (10 <= lease_seconds <= 3600):
            raise ValueError(f"worker_lease_seconds 必须在 10 到 3600 之间，实际为 {lease_seconds}")
        if not 0 < heartbeat_seconds < lease_seconds / 2:
            raise ValueError("worker_heartbeat_seconds 必须大于 0 且小于租约时长的一半")
        if not (0.0 <= retry_base_delay <= retry_max_delay <= 3600.0):
            raise ValueError("retry_base_delay / retry_max_delay 必须满足 0 <= base <= max <= 3600")

        self.db = db
        self.worker_id = worker_id.strip()
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.retry_base_delay = retry_base_delay
        self.retry_max_delay = retry_max_delay
        self.handlers = handlers or JobHandlers(
            check_checkpoint=unconfigured_check_checkpoint, check_quotes=unconfigured_check_quotes,
        )

        self.settings, self.storage, self.cache = settings, storage, cache
        self.tender_model_client = tender_model_client
        self._tender_first = False

    def run_once(self) -> bool:
        """三队列回收过期任务，每次最多领取一条。"""
        reaped = self._reap_one()
        with self.db.pool.connection() as conn:
            expired = conn.execute("SELECT * FROM app.reap_one_expired_tender_job()").fetchone()
            purge_expired = conn.execute("SELECT * FROM app.reap_one_expired_purge_job()").fetchone()
            purge = conn.execute("SELECT * FROM app.dequeue_purge_job(%s,%s)",
                                 (self.worker_id, self.lease_seconds)).fetchone()
        if purge:
            self._execute_purge(purge["tenant_id"], purge["job_id"])
            return True
        for tender in (self._tender_first, not self._tender_first):
            if tender:
                with self.db.pool.connection() as conn:
                    row = conn.execute(
                        "SELECT * FROM app.dequeue_tender_job(%s, %s)", (self.worker_id, self.lease_seconds)
                    ).fetchone()
                if not row:
                    continue
                from .tender_worker import TenderExecution

                self._tender_first = False
                TenderExecution(self, row["tenant_id"], row["job_id"]).run()
            else:
                claimed = self._dequeue_one()
                if claimed is None:
                    continue
                self._tender_first = True
                job_id, tenant_id = claimed
                self._execute_claimed_job(tenant_id, job_id)
            return True
        return reaped or expired is not None or purge_expired is not None

    def _execute_purge(self, tenant, job_id):
        from .purge import StorageCleanupError, purge_project_physical
        from .storage import ObjectStorage

        owner = (tenant, job_id, self.worker_id)
        lease = """tenant_id=%s AND id=%s AND worker_id=%s AND status='running'
                   AND lease_expires_at > clock_timestamp()"""
        with self.db.tenant_tx(tenant) as conn:
            job = conn.execute(f"SELECT * FROM app.purge_jobs WHERE {lease}", owner).fetchone()
        if not job:
            return
        attempt = job["attempt_count"]
        owner = (*owner, attempt)
        lease += " AND attempt_count=%s"
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(self.heartbeat_seconds):
                try:
                    with self.db.tenant_tx(tenant) as conn:
                        if not conn.execute(
                            f"""UPDATE app.purge_jobs SET heartbeat_at=now(),
                                lease_expires_at=now()+make_interval(secs=>%s) WHERE {lease}""",
                            (self.lease_seconds, *owner),
                        ).rowcount:
                            return
                except Exception as exc:
                    log_sanitized_error(logger, "清理续租失败", str(job_id), exc)
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        error = None
        try:
            settings = self.settings or Settings()
            with ExitStack() as resources:
                storage = self.storage
                if storage is None:
                    storage = ObjectStorage(settings)
                    resources.callback(storage.close)
                receipt = purge_project_physical(settings, storage, tenant, job["project_id"],
                                                 worker_db=self.db, cache=self.cache)
            if not receipt["verified_zero_residuals"]:
                error = "清理复查仍有残留"
        except Exception as exc:
            log_sanitized_error(logger, "结标物理清理未完成", str(job_id), exc)
            error = f"物理清理未完成（{type(exc).__name__}）"
            receipt = exc.stats if isinstance(exc, StorageCleanupError) else {}
        finally:
            stop.set()
            thread.join()
        # 重试汇总已提交的删除数，剩余数只认本次复查。
        previous = job["receipt_json"]
        if receipt:
            for layer, info in receipt.items():
                if isinstance(info, dict) and "deleted" in info:
                    info["deleted"] += previous.get(layer, {}).get("deleted", 0)
            receipt["storage_deleted_count"] = receipt["storage"]["deleted"]
        else:
            receipt = previous
        status = "completed" if not error else "failed" if attempt >= job["max_attempts"] else "pending"
        delay = min(self.retry_max_delay or 30, max(1, self.retry_base_delay) * 2 ** (attempt - 1))
        with self.db.tenant_tx(tenant) as conn:
            conn.execute(
                f"""UPDATE app.purge_jobs SET status=%s, worker_id=NULL, lease_expires_at=NULL,
                     available_at=now()+make_interval(secs=>%s), receipt_json=%s, last_error=%s,
                     finished_at=CASE WHEN %s THEN now() END WHERE {lease}""",
                (status, delay if status == "pending" else 0, Jsonb(receipt), error, status != "pending", *owner),
            )

    def run_forever(
        self,
        stop_event: threading.Event,
        *,
        poll_interval: float = 0.5,
        error_backoff: float | None = None,
    ) -> None:
        backoff = min(1.0, max(0.1, poll_interval)) if error_backoff is None else max(0.05, error_backoff)
        while not stop_event.is_set():
            try:
                did_work = self.run_once()
                if not did_work and self.cache is not None:
                    self.cache.sweep_expired()
            except Exception as exc:
                log_sanitized_error(logger, f"Worker 主循环异常 worker_id={self.worker_id}", "worker-loop", exc)
                stop_event.wait(backoff)
                continue
            if not did_work:
                stop_event.wait(poll_interval)

    def _reap_one(self) -> bool:
        with self.db.pool.connection() as conn:
            with conn.transaction():
                row = conn.execute("SELECT job_id, tenant_id FROM app.reap_one_expired_review_job()").fetchone()
                if row is None:
                    return False
                job_id: UUID = row["job_id"]
                tenant_id: UUID = row["tenant_id"]
                with span("worker.reap_expired", worker_id=self.worker_id, tenant_id=tenant_id, job_id=job_id) as reap_span:
                    conn.execute("SELECT pg_catalog.set_config('app.tenant_id', %s, true)", (str(tenant_id),))
                    try:
                        with conn.transaction():  # SAVEPOINT：收尾失败时不回滚外层 reap 已判的 failed
                            self._reconcile_failed_job_in_tx(conn, tenant_id, job_id)
                    except Exception as exc:
                        log_sanitized_error(
                            logger, f"超时回收收尾异常 job_id={job_id}", reap_span.trace_id, exc
                        )
                        reap_span.set(reap_fallback_failed=True)
                        self._fail_run_for_job_in_tx(conn, tenant_id, job_id)
                return True

    def _dequeue_one(self) -> tuple[UUID, UUID] | None:
        with self.db.pool.connection() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT job_id, tenant_id FROM app.dequeue_review_job(%s, %s)",
                    (self.worker_id, self.lease_seconds),
                ).fetchone()
                if row is None:
                    return None
                return row["job_id"], row["tenant_id"]

    def _execute_claimed_job(self, tenant_id: UUID, job_id: UUID) -> None:
        with span("worker.job", worker_id=self.worker_id, tenant_id=tenant_id, job_id=job_id) as root_span:
            try:
                ctx = self._prepare_job_tx(tenant_id, job_id, root_span)
            except Exception as exc:
                log_sanitized_error(logger, f"任务准备异常 job_id={job_id}", root_span.trace_id, exc)
                self._record_prepare_failure_tx(tenant_id, job_id, exc, root_span)
                return
            if ctx is None:
                return

            result: object = None
            failure: BaseException | None = None
            stop_hb = threading.Event()
            hb_thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(ctx, stop_hb),
                name=f"hb-{self.worker_id}",
                daemon=True,
            )
            hb_thread.start()
            try:
                if ctx.job_type == "prepare_run":
                    self.handlers.prepare_run(ctx)
                elif ctx.job_type == "parse_page":
                    result = self.handlers.parse_page(ctx)
                elif ctx.job_type == "check_checkpoint":
                    result = self.handlers.check_checkpoint(ctx)
                elif ctx.job_type == "check_quotes":
                    result = self.handlers.check_quotes(ctx)
                else:
                    raise JobPermanentError(f"未知的任务类型：{ctx.job_type}")
                if isinstance(result, (ParsedPageResult, CheckpointReviewResult, QuoteReviewResult)):
                    ctx.cost_cny = result.cost_cny
            except Exception as exc:
                if isinstance(exc, (ModelOutputError, PageFastFail)):
                    ctx.cost_cny += exc.cost_cny
                failure = exc
                if not isinstance(exc, PageFastFail):
                    log_sanitized_error(logger, f"任务执行异常 job_id={job_id}", root_span.trace_id, exc)
            finally:
                stop_hb.set()
                hb_thread.join(timeout=max(2.0, self.heartbeat_seconds + 1.0))

            self._finalize_job_tx(ctx, result, failure, root_span)

    @staticmethod
    def _lock_live_job(conn: Connection, tenant_id: UUID, job_id: UUID) -> dict | None:
        # 等锁过程中也会过期。先锁行，再取数据库实时时间，不能使用事务开始时的 now()。
        return conn.execute(
            """
            WITH locked AS MATERIALIZED (
                SELECT id, run_id, job_type, target_id, status, attempt_count, max_attempts,
                       worker_id, lease_expires_at
                  FROM app.review_jobs
                 WHERE tenant_id = %s AND id = %s
                   FOR UPDATE
            )
            SELECT * FROM locked WHERE lease_expires_at > clock_timestamp()
            """,
            (tenant_id, job_id),
        ).fetchone()

    def _prepare_job_tx(self, tenant_id: UUID, job_id: UUID, root_span) -> JobContext | None:
        with self.db.tenant_tx(tenant_id) as conn:
            job = self._lock_live_job(conn, tenant_id, job_id)
            if job is None or job["status"] != "leased" or job["worker_id"] != self.worker_id:
                root_span.set(lease_lost=True)
                return None

            root_span.set(run_id=job["run_id"], job_type=job["job_type"], attempt=job["attempt_count"])

            run = conn.execute(
                """
                SELECT id, project_id, is_drill, checkpoint_set_id, bid_batch_id, status, cancel_requested_at
                  FROM app.review_runs
                 WHERE tenant_id = %s AND id = %s
                   FOR UPDATE
                """,
                (tenant_id, job["run_id"]),
            ).fetchone()
            if run["status"] in ("completed", "cancelled", "failed"):
                self._close_job_for_terminal_run_in_tx(
                    conn, tenant_id, run, job_id, job["job_type"], job["target_id"]
                )
                return None

            if run["cancel_requested_at"] is not None:
                self._cancel_job_and_maybe_run_in_tx(conn, tenant_id, run, job_id, job["job_type"], job["target_id"])
                root_span.set(cancelled=True)
                return None

            if run["status"] == "queued":
                run = conn.execute(
                    """
                    UPDATE app.review_runs
                       SET status = 'running', started_at = now()
                     WHERE tenant_id = %s AND id = %s
                    RETURNING id, project_id, is_drill, checkpoint_set_id, bid_batch_id, status, cancel_requested_at
                    """,
                    (tenant_id, run["id"]),
                ).fetchone()

            if job["job_type"] == "prepare_run" and self.handlers.prepare_run is None:
                self._run_prepare_in_tx(conn, tenant_id, run, job_id)
                return None

            page_info: dict | None = None
            cp_info: dict | None = None
            has_ceiling_limit = False

            if job["job_type"] == "parse_page":
                page_info = conn.execute(
                    """
                    SELECT dp.id, dp.document_id, dp.page_no, dp.parse_status,
                           d.file_name, d.storage_path, d.sha256
                      FROM app.document_pages dp
                      JOIN app.documents d ON d.tenant_id = dp.tenant_id AND d.id = dp.document_id
                     WHERE dp.tenant_id = %s AND dp.id = %s
                       FOR UPDATE OF dp
                    """,
                    (tenant_id, job["target_id"]),
                ).fetchone()
                if page_info["parse_status"] == "pending":
                    conn.execute(
                        "UPDATE app.document_pages SET parse_status = 'parsing' WHERE tenant_id = %s AND id = %s",
                        (tenant_id, page_info["id"]),
                    )
            elif job["job_type"] == "check_checkpoint":
                cp_info = conn.execute(
                    """
                    SELECT id, lineage_id, code, category, severity, summary, content_hash, source_refs_json,
                           structured_spec_json
                      FROM app.checkpoints
                     WHERE tenant_id = %s AND id = %s
                    """,
                    (tenant_id, job["target_id"]),
                ).fetchone()
            elif job["job_type"] == "check_quotes":
                has_ceiling_limit = (
                    conn.execute(
                        "SELECT 1 FROM app.tender_lot_limits "
                        "WHERE tenant_id = %s AND checkpoint_set_id = %s "
                        "AND (COALESCE(max_ceiling_price, budget_amount, min_abnormal_price) IS NOT NULL "
                        "OR jsonb_array_length(unit_price_limits_json)>0) LIMIT 1",
                        (tenant_id, run["checkpoint_set_id"]),
                    ).fetchone()
                    is not None
                )

            return JobContext(
                tenant_id=tenant_id,
                run_id=run["id"],
                job_id=job_id,
                job_type=job["job_type"],
                target_id=job["target_id"],
                attempt_count=job["attempt_count"],
                max_attempts=job["max_attempts"],
                bid_batch_id=run["bid_batch_id"],
                checkpoint_set_id=run["checkpoint_set_id"],
                is_drill=run["is_drill"],
                cancel_event=threading.Event(),
                lease_lost_event=threading.Event(),
                page=page_info,
                checkpoint=cp_info,
                has_ceiling_limit=has_ceiling_limit,
                project_id=run["project_id"],
            )

    def _run_prepare_in_tx(self, conn: Connection, tenant_id: UUID, run: dict, prepare_job_id: UUID) -> None:
        # 1. 为投标批次内所有 PDF 的每一页补齐 document_pages 记录
        conn.execute(
            """
            INSERT INTO app.document_pages (tenant_id, document_id, page_no)
            SELECT %s, d.id, gs
              FROM app.documents d
              CROSS JOIN LATERAL generate_series(1, d.page_count) AS gs
             WHERE d.tenant_id = %s AND d.batch_id = %s
            ON CONFLICT (tenant_id, document_id, page_no) DO NOTHING
            """,
            (tenant_id, tenant_id, run["bid_batch_id"]),
        )
        # 2. 若上一次检查留下 parsing 或 fast_fail 状态页，重置为 pending 重新解析（已 ok 页跳过）
        conn.execute(
            """
            UPDATE app.document_pages dp
               SET parse_status = 'pending',
                   parse_route = NULL,
                   error_message = NULL
              FROM app.documents d
             WHERE d.tenant_id = dp.tenant_id AND d.id = dp.document_id
               AND dp.tenant_id = %s AND d.batch_id = %s AND dp.parse_status IN ('parsing', 'fast_fail')
            """,
            (tenant_id, run["bid_batch_id"]),
        )
        # 3. 为未到终态的页建立 parse_page 任务
        conn.execute(
            """
            INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id)
            SELECT %s, %s, 'parse_page', dp.id
              FROM app.document_pages dp
              JOIN app.documents d ON d.tenant_id = dp.tenant_id AND d.id = dp.document_id
             WHERE dp.tenant_id = %s AND d.batch_id = %s AND dp.parse_status NOT IN ('ok', 'fast_fail')
             ORDER BY d.uploaded_at, d.id, dp.page_no
            ON CONFLICT (tenant_id, run_id, job_type, target_id) DO NOTHING
            """,
            (tenant_id, run["id"], tenant_id, run["bid_batch_id"]),
        )
        conn.execute(
            "UPDATE app.review_jobs SET status = 'succeeded' WHERE tenant_id = %s AND id = %s",
            (tenant_id, prepare_job_id),
        )
        self._advance_or_finalize_run_in_tx(conn, tenant_id, run)

    def _heartbeat_loop(self, ctx: JobContext, stop_hb: threading.Event) -> None:
        while not stop_hb.wait(self.heartbeat_seconds):
            try:
                with self.db.tenant_tx(ctx.tenant_id) as conn:
                    renewed = conn.execute(
                        """
                        WITH owned AS MATERIALIZED (
                            SELECT tenant_id, id, lease_expires_at FROM app.review_jobs
                             WHERE tenant_id = %s AND id = %s
                               AND status = 'leased' AND worker_id = %s AND attempt_count = %s
                               FOR UPDATE
                        )
                        UPDATE app.review_jobs j
                           SET heartbeat_at = clock_timestamp(),
                               lease_expires_at = clock_timestamp() + make_interval(secs => %s)
                          FROM owned
                         WHERE j.tenant_id = owned.tenant_id AND j.id = owned.id
                           AND owned.lease_expires_at > clock_timestamp()
                        RETURNING j.id
                        """,
                        (ctx.tenant_id, ctx.job_id, self.worker_id, ctx.attempt_count, self.lease_seconds),
                    ).fetchone()
                    if renewed is None:
                        ctx.lease_lost_event.set()
                        return
                    run_row = conn.execute(
                        "SELECT cancel_requested_at FROM app.review_runs WHERE tenant_id = %s AND id = %s",
                        (ctx.tenant_id, ctx.run_id),
                    ).fetchone()
                    if run_row is not None and run_row["cancel_requested_at"] is not None:
                        ctx.cancel_event.set()
            except Exception as exc:
                log_sanitized_error(logger, f"心跳续租异常 job_id={ctx.job_id}", "heartbeat", exc)

    def _finalize_job_tx(
        self,
        ctx: JobContext,
        result: object,
        failure: BaseException | None,
        root_span,
    ) -> None:
        if failure is None:
            try:
                self._commit_success_tx(ctx, result, root_span)
            except Exception as exc:
                log_sanitized_error(logger, f"任务结果写回被拒 job_id={ctx.job_id}", root_span.trace_id, exc)
                self._record_failure_tx(ctx, exc, root_span, from_writeback=True)
            return

        if isinstance(failure, PageFastFail) and ctx.job_type == "parse_page":
            try:
                self._commit_page_fast_fail_tx(ctx, failure, root_span)
            except Exception as exc:
                log_sanitized_error(logger, f"坏页状态写回被拒 job_id={ctx.job_id}", root_span.trace_id, exc)
                self._record_failure_tx(ctx, exc, root_span, from_writeback=True)
            return

        self._record_failure_tx(ctx, failure, root_span, from_writeback=False)

    def _lock_job_and_run_for_finalize(
        self, conn: Connection, tenant_id: UUID, job_id: UUID, expected_attempt: int | None, root_span,
        *, cost_cny: Decimal = Decimal(0),
    ) -> tuple[dict, dict] | None:
        job = self._lock_live_job(conn, tenant_id, job_id)
        if (
            job is None
            or job["status"] != "leased"
            or job["worker_id"] != self.worker_id
            or (expected_attempt is not None and job["attempt_count"] != expected_attempt)
        ):
            root_span.set(lease_lost=True)
            return None

        run = conn.execute(
            """
            SELECT id, project_id, is_drill, checkpoint_set_id, bid_batch_id, status, cancel_requested_at
              FROM app.review_runs
             WHERE tenant_id = %s AND id = %s
               FOR UPDATE
            """,
            (tenant_id, job["run_id"]),
        ).fetchone()
        if run is None:
            return None
        if run["status"] in ("completed", "cancelled", "failed"):
            self._close_job_for_terminal_run_in_tx(
                conn, tenant_id, run, job["id"], job["job_type"], job["target_id"]
            )
            return None
        # 在租约和轮次校验后统一结算，包括已发出请求后才收到取消的情况。
        self._charge(conn, tenant_id, run["id"], cost_cny)
        if run["cancel_requested_at"] is not None:
            self._cancel_job_and_maybe_run_in_tx(
                conn, tenant_id, run, job["id"], job["job_type"], job["target_id"]
            )
            root_span.set(cancelled=True)
            return None
        return job, run

    @staticmethod
    def _charge(conn, tenant_id, run_id, amount):
        if amount:
            conn.execute(
                "UPDATE app.review_runs SET cost_cny=COALESCE(cost_cny,0)+%s "
                "WHERE tenant_id=%s AND id=%s", (amount, tenant_id, run_id),
            )

    def _commit_success_tx(self, ctx: JobContext, result: object, root_span) -> None:
        with self.db.tenant_tx(ctx.tenant_id) as conn:
            locked = self._lock_job_and_run_for_finalize(
                conn, ctx.tenant_id, ctx.job_id, ctx.attempt_count, root_span, cost_cny=ctx.cost_cny,
            )
            if locked is None:
                return
            _job, run = locked
            self._save_job_result_in_tx(conn, ctx, result)
            if ctx.prepared_pages:
                from .retrieval import write_page_chunks

                for doc_id, page_no, chunks in ctx.prepared_pages:
                    write_page_chunks(conn, tenant_id=ctx.tenant_id, project_id=ctx.project_id,
                                      document_id=doc_id, page_no=page_no, chunks=chunks)
            if ctx.job_type == "prepare_run":
                self._run_prepare_in_tx(conn, ctx.tenant_id, run, ctx.job_id)
                return
            conn.execute(
                "UPDATE app.review_jobs SET status = 'succeeded', error_message = NULL WHERE tenant_id = %s AND id = %s",
                (ctx.tenant_id, ctx.job_id),
            )
            self._advance_or_finalize_run_in_tx(conn, ctx.tenant_id, run)

    def _commit_page_fast_fail_tx(self, ctx: JobContext, failure: PageFastFail, root_span) -> None:
        with self.db.tenant_tx(ctx.tenant_id) as conn:
            locked = self._lock_job_and_run_for_finalize(
                conn, ctx.tenant_id, ctx.job_id, ctx.attempt_count, root_span, cost_cny=ctx.cost_cny,
            )
            if locked is None:
                return
            _job, run = locked
            conn.execute(
                """
                UPDATE app.document_pages
                   SET parse_status = 'fast_fail',
                       parse_route = %s,
                       extracted_text = NULL,
                       bbox_index_json = NULL,
                       page_content_sha256 = NULL,
                       error_message = %s
                 WHERE tenant_id = %s AND id = %s
                """,
                (failure.parse_route, public_page_error(failure.reason), ctx.tenant_id, ctx.target_id),
            )
            conn.execute(
                "UPDATE app.review_jobs SET status = 'succeeded', error_message = NULL WHERE tenant_id = %s AND id = %s",
                (ctx.tenant_id, ctx.job_id),
            )
            root_span.set(page_fast_fail=True)
            self._advance_or_finalize_run_in_tx(conn, ctx.tenant_id, run)

    def _record_failure_tx(
        self,
        ctx: JobContext,
        failure: BaseException,
        root_span,
        *,
        from_writeback: bool,
    ) -> None:
        self._apply_failure_tx(
            ctx.tenant_id,
            ctx.job_id,
            ctx.attempt_count,
            failure,
            root_span,
            from_writeback=from_writeback,
            cost_cny=ctx.cost_cny,
        )

    def _record_prepare_failure_tx(
        self,
        tenant_id: UUID,
        job_id: UUID,
        failure: BaseException,
        root_span,
    ) -> None:
        self._apply_failure_tx(
            tenant_id,
            job_id,
            None,
            failure,
            root_span,
            from_writeback=False,
        )

    def _apply_failure_tx(
        self,
        tenant_id: UUID,
        job_id: UUID,
        expected_attempt: int | None,
        failure: BaseException,
        root_span,
        *,
        from_writeback: bool,
        cost_cny: Decimal = Decimal(0),
    ) -> None:
        with self.db.tenant_tx(tenant_id) as conn:
            locked = self._lock_job_and_run_for_finalize(
                conn, tenant_id, job_id, expected_attempt, root_span, cost_cny=cost_cny,
            )
            if locked is None:
                return
            job, _run = locked
            if isinstance(failure, JobPermanentError):
                err_msg = str(failure).strip() or type(failure).__name__
            elif from_writeback:
                if isinstance(failure, PsycopgError):
                    err_msg = f"写回结果被数据库拒绝（{type(failure).__name__}）"
                else:
                    err_msg = f"写回结果未通过校验（{type(failure).__name__}）"
            else:
                err_msg = f"任务执行异常（{type(failure).__name__}）"

            permanent = isinstance(failure, (JobPermanentError, ModelPermanentError, ModelConfigError))
            if not permanent and job["attempt_count"] < job["max_attempts"]:
                if job["job_type"] == "parse_page":
                    conn.execute(
                        "UPDATE app.document_pages SET parse_status = 'pending' "
                        "WHERE tenant_id = %s AND id = %s AND parse_status = 'parsing'",
                        (tenant_id, job["target_id"]),
                    )
                delay = (
                    min(self.retry_max_delay, self.retry_base_delay * (2 ** max(0, job["attempt_count"] - 1)))
                    if self.retry_base_delay > 0
                    else 0.0
                )
                conn.execute(
                    """
                    UPDATE app.review_jobs
                       SET status = 'pending',
                           worker_id = NULL,
                           lease_expires_at = NULL,
                           available_at = now() + make_interval(secs => %s),
                           error_message = %s
                     WHERE tenant_id = %s AND id = %s
                    """,
                    (delay, err_msg, tenant_id, job_id),
                )
                root_span.set(requeued=True, retry_delay_seconds=delay)
                return

            conn.execute(
                "UPDATE app.review_jobs SET status = 'failed', error_message = %s WHERE tenant_id = %s AND id = %s",
                (err_msg, tenant_id, job_id),
            )
            try:
                with conn.transaction():  # SAVEPOINT：收尾被数据库拒收时保留任务 failed，兜底结束整轮检查
                    self._reconcile_failed_job_in_tx(conn, tenant_id, job_id)
            except Exception as rec_exc:
                log_sanitized_error(
                    logger, f"失败任务收尾异常 job_id={job_id}", root_span.trace_id, rec_exc
                )
                root_span.set(reconcile_fallback_failed=True)
                self._fail_run_for_job_in_tx(conn, tenant_id, job_id)

    @staticmethod
    def _validate_quotes_in_tx(
        conn: Connection, ctx: JobContext, items: list[QuoteItemDraft], findings: list[FindingDraft]
    ) -> list[str]:
        from .quote_engine import has_price_limit, resolve_lot_codes

        # 在报价任务自己的事务内兜底，不能让最后提交的要点任务替它承担失败。
        limits = conn.execute(
            "SELECT lot_code,budget_amount,max_ceiling_price,min_abnormal_price,unit_price_limits_json "
            "FROM app.tender_lot_limits WHERE tenant_id=%s AND checkpoint_set_id=%s",
            (ctx.tenant_id, ctx.checkpoint_set_id),
        ).fetchall()
        codes, limits_by_code = resolve_lot_codes(items, limits)
        missing = {code for code, limit in limits_by_code.items() if has_price_limit(limit)}
        requirement = _quote_requirement(conn, ctx)
        has_summary = False
        docs = {r["id"]: r["page_count"] for r in conn.execute(
            "SELECT id, page_count FROM app.documents WHERE tenant_id = %s AND batch_id = %s",
            (ctx.tenant_id, ctx.bid_batch_id),
        )}
        failed_total = False
        for item, code in zip(items, codes, strict=True):
            if not 1 <= item.page_no <= docs.get(item.bid_doc_id, 0):
                raise ValueError("报价来源不在本轮文件的有效页内")
            if item.row_type not in ("grand_total", "lot_total"):
                continue
            if item.extract_status != "ok":
                failed_total = True
                continue
            # 大写原文和明细汇总都不能替代开标一览表的可比较金额。
            if item.line_total is None or not Decimal(item.line_total).is_finite():
                raise ValueError("总价标为提取成功但缺少有效金额")
            if item.source_table_type == "bid_summary":
                has_summary = True
                missing.discard(code)
        if (failed_total or missing or (not has_summary and requirement != "not_applicable")) and not any(
            f.checkpoint_id is None and f.finding_type == "check_failed" and f.level == "red"
            for f in findings
        ):
            raise ValueError("报价总价提取未成功但缺少红灯系统未完成核查问题")
        return codes

    def _save_job_result_in_tx(self, conn: Connection, ctx: JobContext, result: object) -> None:
        if ctx.job_type == "parse_page":
            assert isinstance(result, ParsedPageResult)
            bbox = None if result.parse_route == "vlm" else Jsonb(result.bbox_index_json or [])
            conn.execute(
                """
                UPDATE app.document_pages
                   SET parse_status = 'ok',
                       parse_route = %s,
                       page_content_sha256 = %s,
                       extracted_text = %s,
                       bbox_index_json = %s,
                       error_message = NULL
                 WHERE tenant_id = %s AND id = %s
                """,
                (
                    result.parse_route,
                    result.page_content_sha256,
                    result.extracted_text,
                    bbox,
                    ctx.tenant_id,
                    ctx.target_id,
                ),
            )
        elif ctx.job_type == "check_checkpoint":
            if isinstance(result, CheckpointReviewResult):
                result = result.findings
            assert isinstance(result, list)
            self._insert_findings_in_tx(conn, ctx.tenant_id, ctx.run_id, result)
        elif ctx.job_type == "check_quotes":
            if isinstance(result, QuoteReviewResult):
                result = (result.items, result.findings)
            assert isinstance(result, tuple) and len(result) == 2
            items, findings = result
            for item in items:
                assert isinstance(item, QuoteItemDraft)
            for f in findings:
                assert isinstance(f, FindingDraft)
            codes = self._validate_quotes_in_tx(conn, ctx, items, findings)
            for item, code in zip(items, codes, strict=True):
                conn.execute(
                    """
                    INSERT INTO app.quote_items
                           (tenant_id, run_id, lot_code, source_table_type, row_type, bid_doc_id, page_no,
                            row_no, item_name, unit_price, quantity, line_total, amount_in_words,
                            confidence, extract_status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        ctx.tenant_id,
                        ctx.run_id,
                        code,
                        item.source_table_type,
                        item.row_type,
                        item.bid_doc_id,
                        item.page_no,
                        item.row_no,
                        item.item_name,
                        item.unit_price,
                        item.quantity,
                        item.line_total,
                        item.amount_in_words,
                        item.confidence,
                        item.extract_status,
                    ),
                )
            self._insert_findings_in_tx(conn, ctx.tenant_id, ctx.run_id, findings)

    def _insert_findings_in_tx(
        self, conn: Connection, tenant_id: UUID, run_id: UUID, findings: list[FindingDraft]
    ) -> None:
        for f in findings:
            assert isinstance(f, FindingDraft)
            conn.execute(
                """
                INSERT INTO app.review_findings
                       (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, checkpoint_snapshot_text,
                        finding_type, level, diff_reason, evidence_refs_json, base_fingerprint)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    tenant_id,
                    run_id,
                    f.checkpoint_id,
                    f.checkpoint_lineage_id,
                    f.checkpoint_snapshot_text,
                    f.finding_type,
                    f.level,
                    f.diff_reason,
                    Jsonb(f.evidence_refs_json),
                    f.base_fingerprint,
                ),
            )

    def _close_job_for_terminal_run_in_tx(
        self,
        conn: Connection,
        tenant_id: UUID,
        run: dict,
        job_id: UUID,
        job_type: str,
        target_id: UUID,
    ) -> None:
        if job_type == "parse_page":
            conn.execute(
                "UPDATE app.document_pages SET parse_status = 'pending' "
                "WHERE tenant_id = %s AND id = %s AND parse_status = 'parsing'",
                (tenant_id, target_id),
            )
        if run["status"] == "cancelled":
            conn.execute(
                "UPDATE app.review_jobs SET status = 'cancelled' "
                "WHERE tenant_id = %s AND id = %s AND status IN ('pending', 'leased')",
                (tenant_id, job_id),
            )
        else:
            conn.execute(
                "UPDATE app.review_jobs SET status = 'failed', error_message = '所属检查已结束，停止未完成任务' "
                "WHERE tenant_id = %s AND id = %s AND status = 'leased'",
                (tenant_id, job_id),
            )

    def _fail_run_for_job_in_tx(self, conn: Connection, tenant_id: UUID, job_id: UUID) -> None:
        job = conn.execute(
            "SELECT run_id, job_type, target_id FROM app.review_jobs WHERE tenant_id = %s AND id = %s",
            (tenant_id, job_id),
        ).fetchone()
        if job is None:
            return
        if job["job_type"] == "parse_page":
            conn.execute(
                "UPDATE app.document_pages SET parse_status = 'pending' "
                "WHERE tenant_id = %s AND id = %s AND parse_status = 'parsing'",
                (tenant_id, job["target_id"]),
            )
        run = conn.execute(
            "SELECT id, status FROM app.review_runs WHERE tenant_id = %s AND id = %s FOR UPDATE",
            (tenant_id, job["run_id"]),
        ).fetchone()
        if run is None:
            return
        if run["status"] in ("queued", "running"):
            conn.execute(
                "UPDATE app.review_runs SET status = 'failed', finished_at = now() "
                "WHERE tenant_id = %s AND id = %s",
                (tenant_id, run["id"]),
            )
        pending_rows = conn.execute(
            """
            UPDATE app.review_jobs
               SET status = 'leased',
                   worker_id = %s,
                   lease_expires_at = now(),
                   heartbeat_at = now()
             WHERE tenant_id = %s AND run_id = %s AND status = 'pending'
            RETURNING id
            """,
            (self.worker_id, tenant_id, run["id"]),
        ).fetchall()
        if pending_rows:
            pending_ids = [r["id"] for r in pending_rows]
            conn.execute(
                "UPDATE app.review_jobs SET status = 'failed', error_message = '所属检查异常终止' "
                "WHERE tenant_id = %s AND id = ANY(%s)",
                (tenant_id, pending_ids),
            )

    def _cancel_job_and_maybe_run_in_tx(
        self,
        conn: Connection,
        tenant_id: UUID,
        run: dict,
        job_id: UUID,
        job_type: str,
        target_id: UUID,
    ) -> None:
        if job_type == "parse_page":
            conn.execute(
                "UPDATE app.document_pages SET parse_status = 'pending' "
                "WHERE tenant_id = %s AND id = %s AND parse_status = 'parsing'",
                (tenant_id, target_id),
            )
        conn.execute(
            "UPDATE app.review_jobs SET status = 'cancelled' WHERE tenant_id = %s AND id = %s AND status IN ('pending', 'leased')",
            (tenant_id, job_id),
        )
        self._cancel_pending_and_close_if_idle_in_tx(conn, tenant_id, run["id"])

    def _cancel_pending_and_close_if_idle_in_tx(self, conn: Connection, tenant_id: UUID, run_id: UUID) -> None:
        conn.execute(
            "UPDATE app.review_jobs SET status = 'cancelled' "
            "WHERE tenant_id = %s AND run_id = %s AND status = 'pending'",
            (tenant_id, run_id),
        )
        active = conn.execute(
            "SELECT count(*) AS n FROM app.review_jobs "
            "WHERE tenant_id = %s AND run_id = %s AND status IN ('pending', 'leased')",
            (tenant_id, run_id),
        ).fetchone()["n"]
        if active == 0:
            conn.execute(
                "UPDATE app.review_runs SET status = 'cancelled', finished_at = now() "
                "WHERE tenant_id = %s AND id = %s AND status IN ('queued', 'running')",
                (tenant_id, run_id),
            )

    def _reconcile_failed_job_in_tx(self, conn: Connection, tenant_id: UUID, job_id: UUID) -> None:
        job = conn.execute(
            "SELECT id, run_id, job_type, target_id, error_message FROM app.review_jobs WHERE tenant_id = %s AND id = %s",
            (tenant_id, job_id),
        ).fetchone()
        if job is None:
            return

        run = conn.execute(
            """
            SELECT id, project_id, is_drill, checkpoint_set_id, bid_batch_id, status, cancel_requested_at
              FROM app.review_runs
             WHERE tenant_id = %s AND id = %s
               FOR UPDATE
            """,
            (tenant_id, job["run_id"]),
        ).fetchone()
        if run is None or run["status"] in ("completed", "cancelled", "failed"):
            return

        if run["cancel_requested_at"] is not None:
            self._cancel_pending_and_close_if_idle_in_tx(conn, tenant_id, run["id"])
            return

        if job["job_type"] == "prepare_run":
            conn.execute(
                "UPDATE app.review_runs SET status = 'failed', finished_at = now() "
                "WHERE tenant_id = %s AND id = %s",
                (tenant_id, run["id"]),
            )
            return

        if run["status"] == "queued":
            run = conn.execute(
                """
                UPDATE app.review_runs
                   SET status = 'running', started_at = now()
                 WHERE tenant_id = %s AND id = %s
                RETURNING id, project_id, is_drill, checkpoint_set_id, bid_batch_id, status, cancel_requested_at
                """,
                (tenant_id, run["id"]),
            ).fetchone()

        if job["job_type"] == "parse_page":
            conn.execute(
                """
                UPDATE app.document_pages
                   SET parse_status = 'fast_fail',
                       extracted_text = NULL,
                       bbox_index_json = NULL,
                       page_content_sha256 = NULL,
                       error_message = %s
                 WHERE tenant_id = %s AND id = %s AND parse_status NOT IN ('ok', 'fast_fail')
                """,
                (public_page_error(job["error_message"] or "页面解析失败"), tenant_id, job["target_id"]),
            )
        elif job["job_type"] == "check_checkpoint":
            cp = conn.execute(
                "SELECT id, lineage_id, severity, summary FROM app.checkpoints WHERE tenant_id = %s AND id = %s",
                (tenant_id, job["target_id"]),
            ).fetchone()
            if cp is not None:
                level = "red" if cp["severity"] == "red" else "need_human"
                conn.execute(
                    """
                    INSERT INTO app.review_findings
                           (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, checkpoint_snapshot_text,
                            finding_type, level, diff_reason)
                    SELECT %s, %s, %s, %s, %s, 'check_failed', %s, %s
                     WHERE NOT EXISTS (
                       SELECT 1 FROM app.review_findings
                        WHERE tenant_id = %s AND run_id = %s AND checkpoint_id = %s AND finding_type = 'check_failed'
                     )
                    """,
                    (
                        tenant_id,
                        run["id"],
                        cp["id"],
                        cp["lineage_id"],
                        cp["summary"],
                        level,
                        CHECK_FAILED_REASON,
                        tenant_id,
                        run["id"],
                        cp["id"],
                    ),
                )
        elif job["job_type"] == "check_quotes":
            conn.execute(
                """
                INSERT INTO app.review_findings
                       (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id,
                        finding_type, level, diff_reason)
                SELECT %s, %s, NULL, NULL, 'check_failed', 'red', %s
                 WHERE NOT EXISTS (
                   SELECT 1 FROM app.review_findings
                    WHERE tenant_id = %s AND run_id = %s AND checkpoint_id IS NULL
                      AND finding_type = 'check_failed' AND level = 'red'
                 )
                """,
                (tenant_id, run["id"], CHECK_FAILED_REASON, tenant_id, run["id"]),
            )

        self._advance_or_finalize_run_in_tx(conn, tenant_id, run)

    def _advance_or_finalize_run_in_tx(self, conn: Connection, tenant_id: UUID, run: dict) -> None:
        if run["status"] in ("completed", "cancelled", "failed"):
            return
        if run["cancel_requested_at"] is not None:
            self._cancel_pending_and_close_if_idle_in_tx(conn, tenant_id, run["id"])
            return

        # 仅在两个阶段的边界检查整批完整性，避免每写完一页都扫描整批文件。
        active = conn.execute(
            "SELECT 1 FROM app.review_jobs WHERE tenant_id = %s AND run_id = %s "
            "AND status IN ('pending', 'leased') LIMIT 1",
            (tenant_id, run["id"]),
        ).fetchone()
        if active:
            return
        # 页码按文件唯一且为正。逐文件核对上下界、总行数、终态，越界页不能顶替缺页。
        integrity = conn.execute(
            """
            SELECT bool_and(pages.complete) AS complete,
                   EXISTS (SELECT 1 FROM app.checkpoints
                            WHERE tenant_id = %s AND checkpoint_set_id = %s
                              AND status <> 'deprecated') AS has_checkpoints
              FROM (
                  SELECT count(dp.id) = d.page_count
                     AND max(dp.page_no) = d.page_count
                     AND bool_and(dp.parse_status IN ('ok', 'fast_fail')) AS complete
                    FROM app.documents d
                    LEFT JOIN app.document_pages dp
                      ON dp.tenant_id = d.tenant_id AND dp.document_id = d.id
                   WHERE d.tenant_id = %s AND d.batch_id = %s
                   GROUP BY d.id, d.page_count
              ) AS pages
            """,
            (tenant_id, run["checkpoint_set_id"], tenant_id, run["bid_batch_id"]),
        ).fetchone()
        if not integrity["complete"] or not integrity["has_checkpoints"]:
            # 已经无任务可推动进度，不能保持 running，也不能误报完成。
            logger.error("检查缺少完整页面或有效要点 run_id=%s", run["id"])
            conn.execute(
                "UPDATE app.review_runs SET status = 'failed', finished_at = now() "
                "WHERE tenant_id = %s AND id = %s",
                (tenant_id, run["id"]),
            )
            return

        has_quotes_job = conn.execute(
            "SELECT 1 FROM app.review_jobs WHERE tenant_id = %s AND run_id = %s AND job_type = 'check_quotes'",
            (tenant_id, run["id"]),
        ).fetchone()
        if not has_quotes_job:
            conn.execute(
                """
                INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id)
                SELECT %s, %s, 'check_checkpoint', c.id
                  FROM app.checkpoints c
                 WHERE c.tenant_id = %s AND c.checkpoint_set_id = %s AND c.status <> 'deprecated'
                 ORDER BY c.code, c.id
                ON CONFLICT (tenant_id, run_id, job_type, target_id) DO NOTHING
                """,
                (tenant_id, run["id"], tenant_id, run["checkpoint_set_id"]),
            )
            conn.execute(
                """
                INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id)
                VALUES (%s, %s, 'check_quotes', %s)
                ON CONFLICT (tenant_id, run_id, job_type, target_id) DO NOTHING
                """,
                (tenant_id, run["id"], run["bid_batch_id"]),
            )
            return

        # 数据库完成触发器继续做最后一道校验。
        conn.execute(
            "UPDATE app.review_runs SET status = 'completed', finished_at = now() "
            "WHERE tenant_id = %s AND id = %s",
            (tenant_id, run["id"]),
        )


def make_stage3_handlers(db, storage, cache, settings, *, model_client, vlm_client=None,
                         embedding_client=None, max_cached_runs: int = 256) -> JobHandlers:
    from .bm25_retrieval import BM25BidIndex, chunk_bid_pages_contextual
    from .pdf_parser import make_native_parse_handler
    from .quote_engine import extract_and_evaluate_quotes
    from .retrieval import TOKENIZER_VERSION, prepare_page_chunks, retrieve_vector_pages, write_page_chunks
    from .stage3_reviewer import (
        build_manual_checklist_findings, check_expired_certificates, compute_base_fingerprint,
        CheckpointBatch, build_static_bid_cache_key, is_low_risk, plan_checkpoint_batches,
        plan_page_cluster_batches, review_checkpoint_batch, review_single_checkpoint,
        should_use_full_bid_prefix, skip_retrieval,
    )
    from .stage1_extractor import resolve_effective_switches
    from .stage3_segment_scan import fuse_three_way, scan_bid_segments

    parse = make_native_parse_handler(storage, cache, settings, vlm_client=vlm_client)

    # 解析完成前无法按可读字数判断路由。启用整书时先写文字，长书再补向量。
    if settings.stage3_vector_rrf_weight == 0:
        embedding_client = None
    early_embedding = None if settings.stage3_full_bid_prefix_enabled else embedding_client

    def prepare_chunks(ctx, text, client):
        try:
            return prepare_page_chunks(tenant_id=ctx.tenant_id, extracted_text=text,
                                       embedding_client=client, should_stop=ctx.should_stop)
        except ModelError as exc:
            logger.warning("页面向量不可用，仅准备文字切片（%s）", type(exc).__name__)
            return prepare_page_chunks(tenant_id=ctx.tenant_id, extracted_text=text)

    def prepare(ctx, page, text):
        chunks = prepare_chunks(ctx, text, early_embedding)
        ctx.prepared_pages.append((page["document_id"], page["page_no"], chunks))

    def missing_pages(ctx, client):
        model = client.model_name if client else None
        with db.tenant_tx(ctx.tenant_id) as conn:
            return conn.execute(
                """SELECT p.document_id,p.page_no,p.extracted_text
                     FROM app.documents d JOIN app.document_pages p
                       ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                    WHERE d.tenant_id=%s AND d.project_id=%s AND d.batch_id=%s
                      AND p.parse_status='ok' AND p.extracted_text <> ''
                      AND NOT EXISTS (
                          SELECT 1 FROM app.document_chunks c
                           WHERE c.tenant_id=p.tenant_id AND c.project_id=d.project_id
                             AND c.document_id=p.document_id AND c.page_no=p.page_no
                             AND c.tokenizer_version=%s
                             AND (%s::text IS NULL OR (c.embedding_model=%s AND c.embedding IS NOT NULL)))
                    ORDER BY p.document_id,p.page_no""",
                (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id, TOKENIZER_VERSION, model, model),
            ).fetchall()

    def prepare_run(ctx):
        for page in missing_pages(ctx, early_embedding):
            if ctx.should_stop():
                return
            prepare(ctx, page, page["extracted_text"])

    def parse_page(ctx: PageParseContext):
        result = parse(ctx)
        if isinstance(ctx, JobContext):
            ctx.cost_cny = result.cost_cny
            if not ctx.should_stop():
                prepare(ctx, ctx.page, result.extracted_text)
        return result

    # 同轮并发只由一个任务构建索引和支付扫描费用。不同轮次不共用慢操作锁。
    ready = threading.Condition()
    runs = OrderedDict()
    building = set()
    if max_cached_runs < 1:
        raise ValueError("max_cached_runs 必须为正")

    def check_stop(ctx):
        if ctx.should_stop():
            raise CancelledError()

    def embed_queries(ctx, checkpoints):
        if embedding_client is None:
            return {}
        summaries = list(dict.fromkeys(row["summary"] for row in checkpoints))
        vectors = {}
        for start in range(0, len(summaries), 10):
            check_stop(ctx)
            batch = summaries[start:start + 10]
            try:
                result = embed_texts(embedding_client, batch, tenant_id=ctx.tenant_id, should_stop=ctx.should_stop)
                vectors.update(zip(batch, result, strict=True))
            except CancelledError:
                raise
            except Exception as exc:
                logger.warning("向量检索不可用，保留词面和分段扫描结果（%s）", type(exc).__name__)
                return {}
        return vectors

    @dataclass
    class RunReview:
        pages: list[dict]
        unreadable_pages: list[int]
        deadline: object
        switches: dict | None
        full_bid: bool
        cache_key: str | None = None
        index: BM25BidIndex | None = None
        by_page: dict = field(default_factory=dict)
        hits: dict = field(default_factory=dict)
        vectors: dict = field(default_factory=dict)
        batches: dict[str, CheckpointBatch] = field(default_factory=dict)
        in_flight: set[str] = field(default_factory=set)
        results: dict[str, CheckpointReviewResult] = field(default_factory=dict)
        warming: set = field(default_factory=set)
        warmed: set = field(default_factory=set)

    def retrieve(ctx, run, cp, vector_cache):
        check_stop(ctx)
        query = cp["summary"]
        ranked = run.index.search_pages(query, category=cp.get("category", ""))
        if query in run.vectors and query not in vector_cache:
            check_stop(ctx)
            try:
                with db.tenant_tx(ctx.tenant_id) as conn:
                    vector_cache[query] = retrieve_vector_pages(
                        conn, tenant_id=ctx.tenant_id, project_id=ctx.project_id,
                        bid_batch_id=ctx.bid_batch_id, query_embedding=run.vectors[query],
                        embedding_model=embedding_client.model_name,
                    )
            except ModelError as exc:
                logger.warning("向量检索不可用，保留词面和分段扫描结果（%s）", type(exc).__name__)
                vector_cache[query] = []
        keys = fuse_three_way([r[0] for r in ranked], vector_cache.get(query, []), run.hits.get(cp["id"], []),
                              vector_weight=settings.stage3_vector_rrf_weight)
        return [run.by_page[k] for k in keys if k in run.by_page][:settings.stage3_retrieval_top_k]

    def load_run(ctx):
        # 扫描完成状态仅由完整的 RunReview 表示。构建中止或淘汰后必须重新扫描。
        scan = settings.stage3_llm_segment_scan_enabled
        with db.tenant_tx(ctx.tenant_id) as conn:
            page_rows = conn.execute(
                """SELECT p.document_id,p.page_no,p.extracted_text,p.page_content_sha256,
                          p.parse_route,p.bbox_index_json,p.parse_status
                     FROM app.documents d JOIN app.document_pages p
                       ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                    WHERE d.tenant_id=%s AND d.project_id=%s AND d.batch_id=%s
                      AND ((p.parse_status='ok' AND p.extracted_text <> '') OR p.parse_status <> 'ok')
                    ORDER BY d.id,p.page_no""",
                (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id),
            ).fetchall()
            pages, unreadable_pages = [], []
            for row in page_rows:
                if row.get("parse_status", "ok") == "ok":
                    if (row.get("extracted_text") or "").strip():
                        pages.append(row)
                else:
                    unreadable_pages.append(row["page_no"])
            projects = conn.execute(
                """SELECT bid_deadline,outline_json,s.tender_switches_json FROM app.projects p
                     JOIN app.checkpoint_sets s ON p.tenant_id=s.tenant_id AND p.id=s.project_id
                    WHERE p.tenant_id=%s AND p.id=%s AND s.id=%s""",
                (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id),
            ).fetchall()
            project = projects[0] if projects else {}
            outline = project.get("outline_json")
            switches = outline.get("tender_switches") if isinstance(outline, dict) else None
            switches = project.get("tender_switches_json") or switches
            checkpoints = []
            full_bid = settings.stage3_full_bid_prefix_enabled and should_use_full_bid_prefix(
                pages, max_pages=settings.stage3_full_bid_max_pages, max_chars=settings.stage3_full_bid_max_chars,
            )
            if switches or settings.stage3_batch_review_enabled or (pages and not full_bid and (scan or embedding_client)):
                rows = conn.execute(
                    """SELECT id,lineage_id,code,summary,category,severity,content_hash,structured_spec_json,
                              source_refs_json
                         FROM app.checkpoints
                        WHERE tenant_id=%s AND project_id=%s AND checkpoint_set_id=%s
                          AND status <> 'deprecated' ORDER BY code,id""",
                    (ctx.tenant_id, ctx.project_id, ctx.checkpoint_set_id),
                ).fetchall()
                switches = resolve_effective_switches(switches, rows)
                checkpoints = [row for row in rows if not skip_retrieval(row)]
        check_stop(ctx)
        run = RunReview(pages, unreadable_pages, project.get("bid_deadline"), switches, full_bid)
        sizes = dict(red_batch_size=settings.stage3_red_batch_size,
                     yellow_batch_size=settings.stage3_yellow_batch_size,
                     low_risk_batch_size=settings.stage3_low_risk_batch_size)
        if full_bid:
            run.cache_key = build_static_bid_cache_key(ctx.tenant_id, pages, switches)
            if settings.stage3_batch_review_enabled:
                batches = plan_checkpoint_batches(checkpoints, **sizes)
                run.batches = {str(cp["id"]): batch for batch in batches for cp in batch.checkpoints}
            return run

        if pages and checkpoints and settings.stage3_full_bid_prefix_enabled and embedding_client is not None:
            for page in missing_pages(ctx, embedding_client):
                check_stop(ctx)
                chunks = prepare_chunks(ctx, page["extracted_text"], embedding_client)
                check_stop(ctx)
                if any(c.vector for c in chunks):
                    with db.tenant_tx(ctx.tenant_id) as conn:
                        # 延后补片不经过任务最终写回，单独锁定并核对当前租约。
                        lease = conn.execute(
                            """WITH locked AS MATERIALIZED (
                                  SELECT j.lease_expires_at FROM app.review_jobs j
                                 JOIN app.review_runs r ON r.tenant_id=j.tenant_id AND r.id=j.run_id
                                WHERE j.tenant_id=%s AND j.run_id=%s AND j.id=%s
                                  AND j.status='leased' AND j.attempt_count=%s
                                  AND r.status='running' AND r.cancel_requested_at IS NULL
                                FOR UPDATE OF j
                               )
                               SELECT 1 FROM locked WHERE lease_expires_at > clock_timestamp()""",
                            (ctx.tenant_id, ctx.run_id, ctx.job_id, ctx.attempt_count),
                        ).fetchone()
                        if not lease:
                            raise CancelledError()
                        write_page_chunks(conn, tenant_id=ctx.tenant_id, project_id=ctx.project_id,
                                          document_id=page["document_id"], page_no=page["page_no"], chunks=chunks)
        run.index = BM25BidIndex(chunk_bid_pages_contextual(pages))

        def charge(amount):
            ctx.cost_cny += amount

        if pages and scan and checkpoints:
            check_stop(ctx)
            try:
                run.hits = scan_bid_segments(
                    pages, checkpoints, tenant_id=ctx.tenant_id, model_client=model_client,
                    on_cost=charge, should_stop=ctx.should_stop,
                    reasoning_effort=settings.stage3_segment_scan_reasoning_effort,
                )
            except (ModelError, NotImplementedError, AssertionError) as exc:
                check_stop(ctx)
                logger.warning("分段扫描不可用，改用 BM25 检索（%s）", type(exc).__name__)
        run.by_page = {(str(p["document_id"]), p["page_no"]): p for p in pages}
        if pages:
            run.vectors = embed_queries(ctx, checkpoints)
        check_stop(ctx)
        if settings.stage3_batch_review_enabled:
            vector_cache = {}
            selected = {str(cp["id"]): retrieve(ctx, run, cp, vector_cache) for cp in checkpoints}
            batches = plan_page_cluster_batches(
                checkpoints, selected, max_cluster_pages=settings.stage3_long_cluster_max_pages, **sizes,
            )
            run.batches = {str(cp["id"]): batch for batch in batches for cp in batch.checkpoints}
            # 已固化每批页集，无需在 LRU 内同时保留索引、查询向量和扫描结果。
            run.index = None
            run.by_page.clear()
            run.vectors.clear()
            run.hits.clear()
        return run

    active = {}

    def prune_finished():
        # 小缓存无需逐次查库。按租户分批核对，慢查询期间允许其他任务取用缓存。
        with ready:
            if len(runs) < min(16, max_cached_runs):
                return
            candidates = {}
            for key in runs:
                if key not in active:
                    candidates.setdefault(key[0], []).append(key)
        for tenant, keys in candidates.items():
            with db.tenant_tx(tenant) as conn:
                ended = conn.execute(
                    """SELECT id FROM app.review_runs WHERE tenant_id=%s AND id=ANY(%s)
                         AND status IN ('completed','cancelled','failed')""",
                    (tenant, [k[2] for k in keys]),
                ).fetchall()
            ended_ids = {row["id"] for row in ended}
            with ready:
                for key in keys:
                    if key[2] in ended_ids and key not in active:
                        runs.pop(key, None)

    @contextmanager
    def use_run(ctx):
        key = (ctx.tenant_id, ctx.project_id, ctx.run_id, ctx.bid_batch_id, ctx.checkpoint_set_id)
        with ready:
            active[key] = active.get(key, 0) + 1
        try:
            yield get_run(ctx, key)
        finally:
            with ready:
                active[key] -= 1
                if not active[key]:
                    del active[key]
                # 不淘汰正在调用或有兄弟任务等待的轮次。
                for candidate in list(runs):
                    if len(runs) <= max_cached_runs:
                        break
                    if candidate not in active:
                        del runs[candidate]

    def get_run(ctx, key):
        with ready:
            while key in building:
                check_stop(ctx)
                ready.wait(timeout=0.5)
            check_stop(ctx)
            if key in runs:
                runs.move_to_end(key)
                return runs[key]
            building.add(key)
        try:
            prune_finished()
            result = load_run(ctx)
            with ready:
                runs[key] = result
            return result
        finally:
            with ready:
                building.remove(key)
                ready.notify_all()

    def single_flight(ctx, run, options):
        cp_id = str(ctx.checkpoint["id"])
        effort = options["reasoning_effort"]
        with ready:
            while True:
                check_stop(ctx)
                if cp_id in run.results:
                    return run.results[cp_id]
                batch = run.batches[cp_id]
                if batch.batch_id not in run.in_flight and effort not in run.warming:
                    run.in_flight.add(batch.batch_id)
                    if run.full_bid and effort not in run.warmed:
                        run.warming.add(effort)
                    break
                ready.wait(timeout=0.25)

        def charge(amount):
            ctx.cost_cny += amount

        try:
            check_stop(ctx)
            result = review_checkpoint_batch(
                list(batch.checkpoints), run.pages if run.full_bid else list(batch.pages),
                **options, should_stop=ctx.should_stop, on_cost=charge,
            )
            check_stop(ctx)
            # 只有整批齐全才发布。失败时不留下半批结果，等待者可重新接手。
            completed = {str(cp["id"]): replace(result.results[str(cp["id"])], cost_cny=Decimal(0))
                         for cp in batch.checkpoints}
            with ready:
                run.results.update(completed)
                for key in completed:
                    del run.batches[key]
                if not run.batches:
                    # 全轮批审已完成，兄弟任务只取轻量结果，不再需要全书及页坐标索引。
                    run.pages = []
                run.warmed.add(effort)
            return replace(completed[cp_id], cost_cny=result.cost_cny)
        finally:
            with ready:
                run.in_flight.remove(batch.batch_id)
                run.warming.discard(effort)
                ready.notify_all()

    def check_checkpoint(ctx):
        check_stop(ctx)
        cp = ctx.checkpoint
        if skip_retrieval(cp):
            return CheckpointReviewResult([])
        before = ctx.cost_cny
        with use_run(ctx) as run:
            scan_cost = ctx.cost_cny - before
            check_stop(ctx)
            options = dict(
                tenant_id=ctx.tenant_id, model_client=model_client, bid_deadline=run.deadline,
                reasoning_effort=settings.stage3_low_risk_reasoning_effort if is_low_risk(cp) else None,
                tender_switches=run.switches, emit_manual=False, all_pages=run.pages,
                unreadable_pages=run.unreadable_pages, cache_key=run.cache_key,
                red_pass_recheck=settings.stage3_red_pass_recheck_enabled,
                propagate_recheck_errors=ctx.attempt_count < ctx.max_attempts,
            )
            if settings.stage3_batch_review_enabled:
                review = single_flight(ctx, run, options)
            else:
                pages = run.pages if run.full_bid else retrieve(ctx, run, cp, {})
                check_stop(ctx)

                def charge(amount):
                    ctx.cost_cny += amount

                review = review_single_checkpoint(cp, pages, **options, on_cost=charge, should_stop=ctx.should_stop)
            return replace(review, cost_cny=review.cost_cny + scan_cost)

    def check_quotes(ctx):
        with db.tenant_tx(ctx.tenant_id) as conn:
            requirement = _quote_requirement(conn, ctx)
            pages = conn.execute(
                """SELECT p.document_id,p.page_no,p.extracted_text,p.page_content_sha256,pr.bid_deadline
                     FROM app.documents d JOIN app.document_pages p
                       ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                     JOIN app.projects pr ON pr.tenant_id=d.tenant_id AND pr.id=d.project_id
                    WHERE d.tenant_id=%s AND d.project_id=%s AND d.batch_id=%s AND p.parse_status='ok'
                    ORDER BY d.id,p.page_no""",
                (ctx.tenant_id, ctx.project_id, ctx.bid_batch_id),
            ).fetchall()
            limits = conn.execute(
                """SELECT lot_code,budget_amount,max_ceiling_price,min_abnormal_price,unit_price_limits_json
                    FROM app.tender_lot_limits
                    WHERE tenant_id=%s AND checkpoint_set_id=%s""",
                (ctx.tenant_id, ctx.checkpoint_set_id),
            ).fetchall()
            checkpoints = conn.execute(
                """SELECT id, code, summary, content_hash, structured_spec_json FROM app.checkpoints
                    WHERE tenant_id=%s AND checkpoint_set_id=%s AND status <> 'deprecated'
                    ORDER BY code, id""",
                (ctx.tenant_id, ctx.checkpoint_set_id),
            ).fetchall()

        def charge(cost):
            ctx.cost_cny += cost

        items, findings, cost = extract_and_evaluate_quotes(
            pages, limits, tenant_id=ctx.tenant_id, model_client=model_client,
            on_cost=charge, should_stop=ctx.should_stop,
            reasoning_effort=settings.stage3_quote_reasoning_effort, quote_requirement=requirement,
        )
        deadline = pages[0].get("bid_deadline") if pages else None
        if deadline and not ctx.should_stop():
            # 报价提取后再读本轮已提交的要点结果，模型调用期间不占用事务。
            with db.tenant_tx(ctx.tenant_id) as conn:
                existing = conn.execute(
                    """SELECT finding_type,level,diff_reason,evidence_refs_json
                         FROM app.review_findings WHERE tenant_id=%s AND run_id=%s""",
                    (ctx.tenant_id, ctx.run_id),
                ).fetchall()
            findings.extend(check_expired_certificates(
                pages, deadline, [FindingDraft(**row) for row in existing] + findings,
            ))
        findings.extend(build_manual_checklist_findings(checkpoints))
        return QuoteReviewResult(items, [
            f if f.base_fingerprint is not None else replace(f, base_fingerprint=compute_base_fingerprint(
                "global", f.evidence_refs_json, f.finding_type, f.level
            )) for f in findings
        ], cost)

    return JobHandlers(parse_page, check_checkpoint, check_quotes, prepare_run)


def run_worker_pool(
    settings: Settings,
    *,
    stop_event: threading.Event | None = None,
    handlers: JobHandlers | None = None,
) -> None:
    if settings.worker_concurrency < 1:
        raise ValueError(f"worker_concurrency 必须 >= 1，实际为 {settings.worker_concurrency}")

    stop_event = stop_event or threading.Event()
    with ExitStack() as resources:
        cache = None
        storage = None
        configured = bool((settings.llm_api_key or "").strip())
        if handlers is None:
            if not configured and settings.app_env == "prod" and not settings.worker_parse_only:
                from .app import UnsafeConfigError

                raise UnsafeConfigError("系统尚未配置合规核查模型，请联系管理员")
            from .pdf_cache import PdfDiskCache
            from .pdf_parser import make_native_parse_handler
            from .storage import ObjectStorage

            storage = ObjectStorage(settings)
            resources.callback(storage.close)
            cache = PdfDiskCache(
                storage,
                root_dir=settings.pdf_cache_dir,
                max_bytes=settings.pdf_cache_max_bytes,
                ttl_seconds=settings.pdf_cache_ttl_seconds,
            )
            resources.callback(cache.close)
            handlers = JobHandlers(
                parse_page=make_native_parse_handler(storage, cache, settings),
                check_checkpoint=unconfigured_check_checkpoint, check_quotes=unconfigured_check_quotes,
            )

        db = Database(
            settings.worker_conninfo(),
            settings.worker_pool_min,
            max(settings.worker_pool_max, settings.worker_concurrency + 2),
            name="bid-precheck-worker",
        )
        model_client = vlm_client = embedding_client = None
        resources.callback(db.close)
        db.open()
        if configured and not settings.worker_parse_only:
            model_client = OpenAICompatibleModelClient(settings)
            resources.callback(model_client.close)
            if cache is not None:  # 显式传入的处理器优先
                config = settings.effective_vlm_config()
                if config:
                    base, key, model = config
                    vlm_client = OpenAICompatibleModelClient(settings.model_copy(update={
                        "llm_base_url": base, "llm_api_key": key, "llm_model": model,
                    }))
                    resources.callback(vlm_client.close)
                if settings.stage3_vector_rrf_weight > 0 and (settings.embedding_api_key or "").strip():
                    embedding_client = OpenAICompatibleEmbeddingClient(settings)
                    resources.callback(embedding_client.close)
                handlers = make_stage3_handlers(
                    db, storage, cache, settings, model_client=model_client,
                    vlm_client=vlm_client, embedding_client=embedding_client,
                )
        workers = [
            ReviewWorker(
                db,
                worker_id=default_worker_id(str(i + 1)) if settings.worker_concurrency > 1 else default_worker_id(),
                lease_seconds=settings.worker_lease_seconds,
                heartbeat_seconds=settings.worker_heartbeat_seconds,
                retry_base_delay=settings.worker_retry_base_delay_seconds,
                retry_max_delay=settings.worker_retry_max_delay_seconds,
                handlers=handlers,
                tender_model_client=model_client, settings=settings, storage=storage, cache=cache,
            )
            for i in range(settings.worker_concurrency)
        ]
        crashed: list[tuple[str, str]] = []
        crash_lock = threading.Lock()

        def _run_thread(worker: ReviewWorker, thread_name: str) -> None:
            try:
                worker.run_forever(stop_event, poll_interval=settings.worker_poll_interval_seconds)
            except BaseException as exc:
                log_sanitized_error(logger, f"Worker 线程异常退出 name={thread_name}", "worker-pool", exc)
                with crash_lock:
                    crashed.append((thread_name, type(exc).__name__))
                stop_event.set()
            else:
                if not stop_event.is_set():
                    with crash_lock:
                        crashed.append((thread_name, "UnexpectedEarlyExit"))
                    stop_event.set()

        threads = [
            threading.Thread(
                target=_run_thread,
                args=(w, f"worker-{i + 1}"),
                name=f"worker-{i + 1}",
            )
            for i, w in enumerate(workers)
        ]
        started = []
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
            for thread in started:
                while thread.is_alive():
                    thread.join(timeout=0.5)
        finally:
            # 部分线程启动失败也要先停下已启动的线程，再释放共用连接池。
            stop_event.set()
            for thread in started:
                if thread.is_alive():
                    thread.join()
        if crashed:
            summary = ", ".join(f"{name}:{err}" for name, err in crashed)
            raise WorkerPoolError(f"后台 Worker 线程意外退出（{summary}）")


def main() -> None:
    setup_trace_logging()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    logger.info("Worker 有效配置与指纹 %s", settings.worker_config_fingerprint())
    stop_event = threading.Event()

    def _stop(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    logger.info("后台 Worker 启动（concurrency=%s, lease=%ss）", settings.worker_concurrency, settings.worker_lease_seconds)
    try:
        run_worker_pool(settings, stop_event=stop_event)
    except WorkerPoolError as exc:
        logger.error("后台 Worker 异常退出：%s", exc)
        raise SystemExit(1) from None
    logger.info("后台 Worker 已安全退出")
