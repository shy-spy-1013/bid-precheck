"""阶段 1 单次领取的执行上下文。写页面、计费、提交结果均核对本次领取。"""

import logging
import threading
from contextlib import ExitStack, contextmanager
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from .config import Settings
from .llm_client import ModelError, ModelTransientError
from .page_errors import public_page_error
from .stage1_extractor import (
    ExtractionResult, ExtractionStopped, TenderPageInput, extract_addendum_diff, extract_tender_documents,
)
from .tracing import log_sanitized_error, span
from .worker import PageFastFail, ReviewWorker, fake_parse_page

logger = logging.getLogger(__name__)

NO_MODEL = "系统尚未配置智能拆解模型，请联系管理员"
NO_BASE_SET = "项目还没有要点表，请先拆解招标文件"
PROPOSAL_EXISTS = "这份招标变更已有解析记录，请先处理或驳回后再重新解析"
BASE_SUPERSEDED = "要点表已更新为新版，请重新解析这份招标变更"
ADDENDUM_FAILED = "招标变更解析未完成，请稍后重试或联系管理员"
FAILED = "招标文件拆解未完成，请稍后重试或联系管理员"
MODEL_FAILED = "智能拆解未能返回可用结果，请重新发起拆解"
EXISTS = "项目已有要点表，未覆盖原有内容"
PURGED = "项目已做结标清理，拆解已停止"
UNREADABLE = "未读到可拆解的文字，请核对招标文件"
PUBLIC_ERRORS = {NO_MODEL, NO_BASE_SET, PROPOSAL_EXISTS, BASE_SUPERSEDED, ADDENDUM_FAILED,
                 FAILED, MODEL_FAILED, EXISTS, PURGED, UNREADABLE, "任务处理超时且重试次数已用完"}


class TenderExecution:
    def __init__(self, worker: ReviewWorker, tenant_id: UUID, job_id: UUID):
        self.worker = worker
        self.tenant_id = tenant_id
        self.job_id = job_id
        self.db = worker.db
        self.stopped = threading.Event()
        self.finished = threading.Event()
        self.page = None
        self._exact_cost = self._recorded_cost = Decimal(0)

    def should_stop(self):
        return self.stopped.is_set()

    def run(self):
        with self.db.tenant_tx(self.tenant_id) as conn:
            job = conn.execute(
                """SELECT * FROM app.tender_jobs WHERE tenant_id=%s AND id=%s
                   AND status='running' AND worker_id=%s AND lease_expires_at > clock_timestamp()
                   FOR UPDATE""", (self.tenant_id, self.job_id, self.worker.worker_id),
            ).fetchone()
            if not job:
                return
            self.job = job
            self.project_id = job["project_id"]
            self.owner = (self.tenant_id, self.job_id, self.worker.worker_id, job["attempt_count"])
            if job["cancel_requested_at"]:
                self._cancel(conn)
                return
        heartbeat = threading.Thread(target=self._heartbeat, daemon=True, name=f"tender-{self.job_id}")
        heartbeat.start()
        try:
            with span("worker.tender", tenant_id=self.tenant_id, job_id=self.job_id) as root:
                change = job["job_kind"] == "parse_addendum"
                failure = ADDENDUM_FAILED if change else FAILED
                try:
                    if change:
                        base, error = self._base()
                        if error:
                            self._fail(error)
                            return
                    if self.worker.tender_model_client is None:
                        self._fail(NO_MODEL)
                        return
                    pages = self._pages()
                    if not any(p.text.strip() for p in pages):
                        self._fail(UNREADABLE)
                        return
                    settings = getattr(self.worker.tender_model_client, "_settings", None)
                    options = dict(
                        tenant_id=self.tenant_id, model_client=self.worker.tender_model_client,
                        max_workers=min(3, getattr(settings, "llm_tenant_max_concurrency", 3)),
                        should_stop=self.should_stop, on_progress=self._progress, on_cost=self._charge,
                    )
                    if change:
                        sid = base.pop("id")
                        lock_version = base.pop("base_lock_version")
                        result = extract_addendum_diff(pages, **base, **options)
                        try:
                            self._publish_addendum(sid, lock_version, result)
                        except UniqueViolation:
                            self._fail(PROPOSAL_EXISTS)
                    else:
                        self._publish(extract_tender_documents(
                            pages, **options,
                            switches_reasoning_effort=getattr(settings, "stage1_switches_reasoning_effort", None),
                        ))
                except ExtractionStopped:
                    self._fail(failure)  # 再锁行分辨取消、项目清理或已易主
                except Exception as exc:
                    log_sanitized_error(logger, "招标文件拆解失败", root.trace_id, exc)
                    self._fail(MODEL_FAILED if isinstance(exc, ModelError) else failure,
                               transient=isinstance(exc, ModelTransientError))
        finally:
            self.finished.set()
            heartbeat.join(timeout=2)

    def _heartbeat(self):
        while not self.finished.wait(self.worker.heartbeat_seconds):
            try:
                with self.db.tenant_tx(self.tenant_id) as conn:
                    row = conn.execute(
                        """UPDATE app.tender_jobs SET heartbeat_at=clock_timestamp(),
                               lease_expires_at=clock_timestamp()+make_interval(secs=>%s)
                           WHERE tenant_id=%s AND id=%s AND worker_id=%s AND attempt_count=%s
                             AND status='running' AND lease_expires_at > clock_timestamp()
                           RETURNING cancel_requested_at""", (self.worker.lease_seconds, *self.owner),
                    ).fetchone()
                if not row:
                    self.stopped.set()
                    return
                if row["cancel_requested_at"]:
                    # 等在途请求结算。期间继续续租，防止费用写回前另一槽位抢走任务。
                    self.stopped.set()
            except Exception as exc:
                log_sanitized_error(logger, "拆解任务续期失败", str(self.job_id), exc)
                self.stopped.set()
                return

    def _owned(self, conn):
        return conn.execute(
            """SELECT cancel_requested_at FROM app.tender_jobs
               WHERE tenant_id=%s AND id=%s AND worker_id=%s AND attempt_count=%s
                 AND status='running' AND lease_expires_at > clock_timestamp() FOR UPDATE""", self.owner,
        ).fetchone()

    def _project_ok(self, conn, *, publish=False):
        return conn.execute(
            "SELECT 1 FROM app.projects WHERE tenant_id=%s AND id=%s AND purged_at IS NULL "
            + ("FOR UPDATE" if publish else "FOR SHARE"), (self.tenant_id, self.job["project_id"]),
        ).fetchone()

    @contextmanager
    def _active_tx(self):
        with self.db.tenant_tx(self.tenant_id) as conn:
            if not self._project_ok(conn):
                raise ExtractionStopped
            row = self._owned(conn)
            if not row or row["cancel_requested_at"] or self.should_stop():
                raise ExtractionStopped
            yield conn

    def _cancel(self, conn):
        conn.execute(
            "UPDATE app.tender_jobs SET status='cancelled',finished_at=now() WHERE tenant_id=%s AND id=%s",
            (self.tenant_id, self.job_id),
        )

    def _fail(self, message, *, transient=False):
        with self.db.tenant_tx(self.tenant_id) as conn:
            active = self._project_ok(conn)
            row = self._owned(conn)
            if not row:
                return
            if row["cancel_requested_at"]:
                self._cancel(conn)
                return
            attempt = self.job["attempt_count"]
            if active and transient and attempt < self.job["max_attempts"]:
                delay = min(self.worker.retry_max_delay, self.worker.retry_base_delay * 2 ** (attempt - 1))
                conn.execute(
                    """UPDATE app.tender_jobs SET status='queued',worker_id=NULL,lease_expires_at=NULL,
                           heartbeat_at=NULL,available_at=now()+make_interval(secs=>%s)
                       WHERE tenant_id=%s AND id=%s""", (delay, self.tenant_id, self.job_id),
                )
            else:
                conn.execute(
                    """UPDATE app.tender_jobs SET status='failed',finished_at=now(),error_message=%s
                       WHERE tenant_id=%s AND id=%s""",
                    (message if active else PURGED, self.tenant_id, self.job_id),
                )

    def _progress(self, done, total):
        with self._active_tx() as conn:
            conn.execute(
                "UPDATE app.tender_jobs SET segments_done=%s,segments_total=%s WHERE tenant_id=%s AND id=%s",
                (done, total, self.tenant_id, self.job_id),
            )

    def _charge(self, amount: Decimal):
        # 模型返回时可能刚有人申请取消。先记已产生的费用，再停止下一次调用。
        # 同一领取的计费回调串行执行。只写累计费用舍入后的增量，避免逐笔抹零。
        exact = self._exact_cost + amount
        rounded = exact.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        with self.db.tenant_tx(self.tenant_id) as conn:
            row = self._owned(conn)
            if not row:
                raise ExtractionStopped
            conn.execute(
                "UPDATE app.tender_jobs SET cost_cny=cost_cny+%s WHERE tenant_id=%s AND id=%s",
                (rounded - self._recorded_cost, self.tenant_id, self.job_id),
            )
            if row["cancel_requested_at"]:
                self.stopped.set()
        self._exact_cost, self._recorded_cost = exact, rounded

    def _pages(self):
        with self._active_tx() as conn:
            rows = conn.execute(
                """SELECT d.id AS document_id,d.sha256,d.storage_path,d.file_name,n.page_no,
                          dp.parse_status,dp.extracted_text
                     FROM app.documents d CROSS JOIN LATERAL generate_series(1,d.page_count) n(page_no)
                     LEFT JOIN app.document_pages dp ON dp.tenant_id=d.tenant_id
                       AND dp.document_id=d.id AND dp.page_no=n.page_no
                    WHERE d.tenant_id=%s AND d.batch_id=%s AND d.project_id=%s
                    ORDER BY d.uploaded_at,d.id,n.page_no""",
                (self.tenant_id, self.job["batch_id"], self.job["project_id"]),
            ).fetchall()
            conn.execute(
                """UPDATE app.tender_jobs SET pages_total=%s,pages_done=0,segments_total=0,segments_done=0
                   WHERE tenant_id=%s AND id=%s""", (len(rows), self.tenant_id, self.job_id),
            )
        parse = self.worker.handlers.parse_page
        with ExitStack() as resources:
            # 直接构造 ReviewWorker 时，F3 的空白页替身不能用于真实招标书。
            if parse is fake_parse_page and any(row["parse_status"] != "ok" for row in rows):
                from .pdf_cache import PdfDiskCache
                from .pdf_parser import make_native_parse_handler
                from .storage import ObjectStorage

                settings = Settings()
                storage = ObjectStorage(settings)
                resources.callback(storage.close)
                cache = PdfDiskCache(storage, root_dir=settings.pdf_cache_dir,
                                     max_bytes=settings.pdf_cache_max_bytes,
                                     ttl_seconds=settings.pdf_cache_ttl_seconds)
                resources.callback(cache.close)
                parse = make_native_parse_handler(storage, cache, settings)
            pages = []
            for done, row in enumerate(rows, 1):
                if self.should_stop():
                    raise ExtractionStopped
                self.page = row
                result = error = None
                if row["parse_status"] != "ok":
                    try:
                        result = parse(self)
                    except PageFastFail as exc:
                        error = public_page_error(exc.reason)
                        cost = exc.cost_cny
                    else:
                        cost = getattr(result, "cost_cny", 0)
                    # 读图失败也可能产生费用，先按本次领取结算，再检查取消并写页。
                    if cost > 0:
                        self._charge(cost)
                    row["parse_status"] = "fast_fail" if error else "ok"
                    row["extracted_text"] = result.extracted_text if result else None
                with self._active_tx() as conn:
                    if result or error:
                        conn.execute(
                            """INSERT INTO app.document_pages AS dp
                                (tenant_id,document_id,page_no,parse_status,parse_route,extracted_text,
                                 page_content_sha256,bbox_index_json,error_message)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (tenant_id,document_id,page_no) DO UPDATE SET
                                 parse_status=excluded.parse_status,parse_route=excluded.parse_route,
                                 extracted_text=excluded.extracted_text,page_content_sha256=excluded.page_content_sha256,
                                 bbox_index_json=excluded.bbox_index_json,error_message=excluded.error_message
                               WHERE dp.parse_status <> 'ok'""",
                            (self.tenant_id, row["document_id"], row["page_no"], row["parse_status"],
                             result.parse_route if result else None, row["extracted_text"],
                             result.page_content_sha256 if result else None,
                             Jsonb(result.bbox_index_json) if result and result.bbox_index_json is not None else None,
                             error),
                        )
                    conn.execute(
                        "UPDATE app.tender_jobs SET pages_done=%s WHERE tenant_id=%s AND id=%s",
                        (done, self.tenant_id, self.job_id),
                    )
                pages.append(TenderPageInput(row["document_id"], row["file_name"], row["page_no"],
                                             row["extracted_text"] or "", row["parse_status"]))
            return pages

    def _publish(self, result: ExtractionResult):
        tenant, project = self.tenant_id, self.job["project_id"]
        with self.db.tenant_tx(tenant) as conn:
            active = self._project_ok(conn, publish=True)
            row = self._owned(conn)
            if not row:
                return
            if row["cancel_requested_at"]:
                self._cancel(conn)
                return
            if not active or conn.execute(
                "SELECT 1 FROM app.checkpoint_sets WHERE tenant_id=%s AND project_id=%s AND status<>'superseded'",
                (tenant, project),
            ).fetchone():
                conn.execute(
                    """UPDATE app.tender_jobs SET status='failed',finished_at=now(),error_message=%s
                       WHERE tenant_id=%s AND id=%s""", (EXISTS if active else PURGED, tenant, self.job_id),
                )
                return
            rules = result.quote_correction_override
            set_id = conn.execute(
                """INSERT INTO app.checkpoint_sets (tenant_id,project_id,source_batch_id,quote_correction_rules_json,tender_switches_json)
                   VALUES (%s,%s,%s,COALESCE(%s::jsonb,app.default_quote_correction_rules()),%s) RETURNING id""",
                (tenant, project, self.job["batch_id"], Jsonb(rules) if rules else None,
                 Jsonb(result.outline_json.get("tender_switches", {}))),
            ).fetchone()["id"]
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO app.checkpoints (tenant_id,project_id,checkpoint_set_id,lineage_id,
                       code,category,severity,summary,content_hash,is_drill,source_refs_json,structured_spec_json)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false,%s,%s)""",
                    [(tenant, project, set_id, cp["lineage_id"], cp["code"], cp["category"], cp["severity"],
                      cp["summary"], cp["content_hash"], Jsonb(cp["source_refs_json"]),
                      Jsonb(cp.get("structured_spec_json") or {})) for cp in result.checkpoints],
                )
                cur.executemany(
                    """INSERT INTO app.tender_lot_limits (tenant_id,checkpoint_set_id,lot_code,budget_amount,
                       max_ceiling_price,min_abnormal_price,source_doc_id,source_page,unit_price_limits_json)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    [(tenant, set_id, lot.lot_code, lot.budget_amount_yuan, lot.max_ceiling_price_yuan,
                      lot.min_abnormal_price_yuan, lot.source_doc_id, lot.source_page,
                      Jsonb([u.model_dump(mode="json") for u in lot.unit_price_limits])) for lot in result.lot_limits],
                )
            conn.execute(
                "UPDATE app.projects SET outline_json=%s WHERE tenant_id=%s AND id=%s",
                (Jsonb(result.outline_json), tenant, project),
            )
            conn.execute(
                """UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_checkpoint_set_id=%s,
                       candidate_bid_deadline=%s WHERE tenant_id=%s AND id=%s""",
                (set_id, result.candidate_bid_deadline, tenant, self.job_id),
            )

    def _proposal_exists(self, conn):
        return conn.execute(
            """SELECT 1 FROM app.addendum_proposals WHERE tenant_id=%s AND addendum_batch_id=%s
               AND status<>'rejected'""", (self.tenant_id, self.job["batch_id"]),
        ).fetchone()

    def _base(self):
        with self._active_tx() as conn:
            base = conn.execute(
                """SELECT s.id,s.lock_version AS base_lock_version,p.bid_deadline AS current_bid_deadline,
                          COALESCE(NULLIF(s.tender_switches_json,'{}'),
                                   CASE WHEN jsonb_typeof(p.outline_json->'tender_switches')='object'
                                        THEN p.outline_json->'tender_switches' END,'{}')
                            AS base_tender_switches FROM app.checkpoint_sets s
                   JOIN app.projects p ON p.tenant_id=s.tenant_id AND p.id=s.project_id
                   WHERE s.tenant_id=%s AND s.project_id=%s AND s.status<>'superseded'""",
                (self.tenant_id, self.job["project_id"]),
            ).fetchone()
            if not base:
                return None, NO_BASE_SET
            if self._proposal_exists(conn):
                return None, PROPOSAL_EXISTS
            args = self.tenant_id, base["id"]
            base["base_checkpoints"] = conn.execute(
                """SELECT lineage_id,code,category,severity,summary,version,content_hash,source_refs_json FROM app.checkpoints
                   WHERE tenant_id=%s AND checkpoint_set_id=%s AND status<>'deprecated' ORDER BY code""", args,
            ).fetchall()
            base["base_lot_limits"] = conn.execute(
                """SELECT lot_code,budget_amount,max_ceiling_price,min_abnormal_price FROM app.tender_lot_limits
                   WHERE tenant_id=%s AND checkpoint_set_id=%s ORDER BY lot_code""", args,
            ).fetchall()
            return base, None

    def _publish_addendum(self, sid, lock_version, result):
        tenant, project = self.tenant_id, self.job["project_id"]
        with self.db.tenant_tx(tenant) as conn:
            active = self._project_ok(conn, publish=True)
            row = self._owned(conn)
            if not row:
                return
            if row["cancel_requested_at"]:
                self._cancel(conn)
                return
            error = None
            if not active:
                error = PURGED
            elif not conn.execute(
                """SELECT 1 FROM app.checkpoint_sets WHERE tenant_id=%s AND project_id=%s
                   AND id=%s AND status<>'superseded'""", (tenant, project, sid),
            ).fetchone():
                error = BASE_SUPERSEDED
            elif self._proposal_exists(conn):
                error = PROPOSAL_EXISTS
            if error:
                conn.execute(
                    """UPDATE app.tender_jobs SET status='failed',finished_at=now(),error_message=%s
                       WHERE tenant_id=%s AND id=%s""", (error, tenant, self.job_id),
                )
                return
            proposal = conn.execute(
                """INSERT INTO app.addendum_proposals
                   (tenant_id,project_id,base_checkpoint_set_id,base_lock_version,addendum_batch_id,status)
                   VALUES (%s,%s,%s,%s,%s,'parsing') RETURNING id""",
                (tenant, project, sid, lock_version, self.job["batch_id"]),
            ).fetchone()["id"]
            conn.execute(
                """UPDATE app.addendum_proposals SET status='pending_confirm', diff_items_json=%s
                   WHERE tenant_id=%s AND id=%s""", (Jsonb(result.diff_items), tenant, proposal),
            )
            conn.execute(
                """UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_proposal_id=%s
                   WHERE tenant_id=%s AND id=%s""", (proposal, tenant, self.job_id),
            )
