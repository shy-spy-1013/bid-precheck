-- 第 9 批（M5-A 包 1）：阶段 1 的初版拆解和招标变更解析，独立于交标前检查。
-- migrate:up

CREATE TABLE app.tender_jobs (
  id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                uuid NOT NULL,
  project_id               uuid NOT NULL,
  batch_id                 uuid NOT NULL,
  job_kind                 text NOT NULL CHECK (job_kind IN ('extract_tender', 'parse_addendum')),
  status                   text NOT NULL DEFAULT 'queued'
                             CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
  pages_total              integer NOT NULL DEFAULT 0 CHECK (pages_total >= 0),
  pages_done               integer NOT NULL DEFAULT 0 CHECK (pages_done >= 0 AND pages_done <= pages_total),
  segments_total           integer NOT NULL DEFAULT 0 CHECK (segments_total >= 0),
  segments_done            integer NOT NULL DEFAULT 0 CHECK (segments_done >= 0 AND segments_done <= segments_total),
  attempt_count            integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  max_attempts             integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 10),
  worker_id                text,
  lease_expires_at         timestamptz,
  heartbeat_at             timestamptz,
  available_at             timestamptz NOT NULL DEFAULT now(),
  dispatched_at            timestamptz,
  cost_cny                 numeric(12,4) NOT NULL DEFAULT 0 CHECK (cost_cny >= 0),
  candidate_bid_deadline   timestamptz,
  result_checkpoint_set_id uuid,
  result_proposal_id       uuid,
  error_message            text,
  created_at               timestamptz NOT NULL DEFAULT now(),
  started_at               timestamptz,
  finished_at              timestamptz,
  cancel_requested_at      timestamptz,
  FOREIGN KEY (tenant_id, project_id) REFERENCES app.projects (tenant_id, id),
  FOREIGN KEY (tenant_id, project_id, batch_id) REFERENCES app.document_batches (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, project_id, result_checkpoint_set_id) REFERENCES app.checkpoint_sets (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, result_proposal_id) REFERENCES app.addendum_proposals (tenant_id, id),
  CONSTRAINT tender_jobs_finish_check CHECK (
    (status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
  CONSTRAINT tender_jobs_result_check CHECK (
    (result_checkpoint_set_id IS NOT NULL) = (status = 'completed' AND job_kind = 'extract_tender')
    AND (result_proposal_id IS NOT NULL) = (status = 'completed' AND job_kind = 'parse_addendum')),
  CONSTRAINT tender_jobs_queued_check CHECK (
    status <> 'queued' OR (worker_id IS NULL AND lease_expires_at IS NULL))
);

COMMENT ON COLUMN app.tender_jobs.candidate_bid_deadline IS '候选截标时间，人工确认后由 Web 更新项目';
COMMENT ON COLUMN app.tender_jobs.error_message IS '仅写脱敏错误提示，禁止写入文档原文';

CREATE UNIQUE INDEX tender_jobs_one_active_per_batch
  ON app.tender_jobs (tenant_id, batch_id) WHERE status IN ('queued', 'running');
CREATE INDEX tender_jobs_tenant_ready_idx
  ON app.tender_jobs (tenant_id, created_at, id) WHERE status IN ('queued', 'running');
CREATE INDEX tender_jobs_tenant_dispatched_idx
  ON app.tender_jobs (tenant_id, dispatched_at DESC) WHERE dispatched_at IS NOT NULL;

ALTER TABLE app.tender_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.tender_jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.tender_jobs FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id()) WITH CHECK (tenant_id = app.current_tenant_id());
CREATE POLICY dequeuer_all ON app.tender_jobs FOR ALL TO job_dequeuer
  USING (true) WITH CHECK (true);

CREATE FUNCTION app.tender_jobs_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF NEW.status <> 'queued' OR NEW.attempt_count <> 0 OR NEW.worker_id IS NOT NULL
     OR NEW.lease_expires_at IS NOT NULL OR NEW.heartbeat_at IS NOT NULL
     OR NEW.dispatched_at IS NOT NULL OR NEW.started_at IS NOT NULL OR NEW.finished_at IS NOT NULL
     OR NEW.cancel_requested_at IS NOT NULL OR NEW.result_checkpoint_set_id IS NOT NULL
     OR NEW.result_proposal_id IS NOT NULL THEN
    RAISE EXCEPTION '新任务必须排队，不能预填领取、取消或结果记录';
  END IF;

  -- 与结标清理串行。已封存批次由 002 禁改。
  PERFORM 1 FROM app.projects p
   WHERE p.tenant_id = NEW.tenant_id AND p.id = NEW.project_id
     AND NOT p.is_drill AND p.purged_at IS NULL
     FOR SHARE;
  IF NOT FOUND THEN
    RAISE EXCEPTION '只能为未清理的正式项目创建任务';
  END IF;
  PERFORM 1 FROM app.document_batches b
   WHERE b.tenant_id = NEW.tenant_id AND b.project_id = NEW.project_id AND b.id = NEW.batch_id
     AND b.status = 'sealed'
     AND ((NEW.job_kind = 'extract_tender' AND b.batch_type = 'tender_init')
       OR (NEW.job_kind = 'parse_addendum' AND b.batch_type = 'addendum'));
  IF NOT FOUND THEN
    RAISE EXCEPTION '必须使用本项目已封存且类型匹配的批次';
  END IF;

  -- 同一条 INSERT 内按 id 打破平局，客户端不能通过倒填时间插队。
  NEW.created_at := statement_timestamp();
  RETURN NEW;
END
$$;

CREATE TRIGGER tender_jobs_insert_guard BEFORE INSERT ON app.tender_jobs
  FOR EACH ROW EXECUTE FUNCTION app.tender_jobs_before_insert();

CREATE FUNCTION app.tender_jobs_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  allowed app.tender_jobs%ROWTYPE;
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.batch_id, NEW.job_kind, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.batch_id, OLD.job_kind, OLD.created_at) THEN
    RAISE EXCEPTION '不能修改任务标识、归属、类型或创建时间';
  END IF;
  IF OLD.status IN ('completed', 'failed', 'cancelled') THEN
    RAISE EXCEPTION '已结束的任务不能再修改';
  END IF;

  IF current_user = 'app_web' THEN
    -- 从旧行构造唯一允许写回的内容，防止日后增加列权限时一并放开其他字段。
    allowed := OLD;
    allowed.cancel_requested_at := COALESCE(OLD.cancel_requested_at, NEW.cancel_requested_at);
    IF OLD.status = 'queued' AND NEW.status = 'cancelled' THEN
      allowed.status := 'cancelled';
      allowed.finished_at := NEW.finished_at;
    END IF;
    IF NEW.cancel_requested_at IS NULL OR NEW IS DISTINCT FROM allowed THEN
      RAISE EXCEPTION 'Web 只能请求取消，或直接取消排队中的任务';
    END IF;
  END IF;

  -- 出队及回收不会带提案，不能让 job_dequeuer 在这些路径访问业务表。
  IF NEW.result_proposal_id IS NOT NULL THEN
    PERFORM 1 FROM app.addendum_proposals p
     WHERE p.tenant_id = NEW.tenant_id AND p.project_id = NEW.project_id
       AND p.addendum_batch_id = NEW.batch_id AND p.id = NEW.result_proposal_id;
    IF NOT FOUND THEN
      RAISE EXCEPTION '招标变更提案不属于该项目和批次';
    END IF;
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER tender_jobs_update_guard BEFORE UPDATE ON app.tender_jobs
  FOR EACH ROW EXECUTE FUNCTION app.tender_jobs_before_update();

GRANT SELECT, INSERT, UPDATE (status, finished_at, cancel_requested_at) ON app.tender_jobs TO app_web;
GRANT SELECT, UPDATE (status, pages_total, pages_done, segments_total, segments_done,
  worker_id, lease_expires_at, heartbeat_at, available_at, cost_cny, candidate_bid_deadline,
  result_checkpoint_set_id, result_proposal_id, error_message, started_at, finished_at)
  ON app.tender_jobs TO app_worker;
GRANT SELECT, UPDATE (status, worker_id, lease_expires_at, heartbeat_at, started_at, finished_at,
  dispatched_at, attempt_count, error_message) ON app.tender_jobs TO job_dequeuer;
GRANT UPDATE (outline_json) ON app.projects TO app_worker;

-- 与 009 相同的租户排序。按顺序尝试各租户，首个租户的候选全被锁时继续。
GRANT CREATE ON SCHEMA app TO job_dequeuer;
SET LOCAL ROLE job_dequeuer;
CREATE FUNCTION app.dequeue_tender_job(p_worker_id text, p_lease_seconds integer DEFAULT 300)
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  cand_tenant uuid;
BEGIN
  IF p_worker_id IS NULL OR p_worker_id !~ '[^[:space:]]' THEN
    RAISE EXCEPTION '领任务必须带 Worker 编号';
  END IF;
  IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 3600 THEN
    RAISE EXCEPTION '租约时长必须在 10–3600 秒之间，实际为 %', p_lease_seconds;
  END IF;

  FOR cand_tenant IN
    WITH ready AS (
      SELECT j.tenant_id, j.created_at
        FROM app.tender_jobs j
       WHERE ((j.status = 'queued' AND j.available_at <= now())
              OR (j.status = 'running' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
    ),
    tenant_stats AS (
      SELECT r.tenant_id,
             min(r.created_at) AS oldest_ready_at,
             (SELECT count(*)
                FROM app.tender_jobs l
               WHERE l.tenant_id = r.tenant_id
                 AND l.status = 'running'
                 AND l.lease_expires_at >= now()) AS active_running,
             (SELECT max(d.dispatched_at)
                FROM app.tender_jobs d
               WHERE d.tenant_id = r.tenant_id
                 AND d.dispatched_at IS NOT NULL) AS last_dispatched_at
        FROM ready r
       GROUP BY r.tenant_id
    )
    SELECT ts.tenant_id
      FROM tenant_stats ts
     ORDER BY ts.active_running ASC,
              ts.last_dispatched_at ASC NULLS FIRST,
              ts.oldest_ready_at ASC,
              ts.tenant_id ASC
  LOOP
    RETURN QUERY
    WITH picked AS (
      SELECT j.id
        FROM app.tender_jobs j
       WHERE j.tenant_id = cand_tenant
         AND ((j.status = 'queued' AND j.available_at <= now())
              OR (j.status = 'running' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
       ORDER BY j.created_at, j.id
       LIMIT 1
         FOR UPDATE SKIP LOCKED)
    UPDATE app.tender_jobs j
       SET status           = 'running',
           worker_id        = p_worker_id,
           lease_expires_at = now() + make_interval(secs => p_lease_seconds),
           heartbeat_at     = now(),
           started_at       = COALESCE(j.started_at, now()),
           dispatched_at    = clock_timestamp(),
           attempt_count    = j.attempt_count + 1
      FROM picked
     WHERE j.id = picked.id
    RETURNING j.id, j.tenant_id;

    IF FOUND THEN
      RETURN;
    END IF;
  END LOOP;
END
$$;

CREATE FUNCTION app.reap_one_expired_tender_job()
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
  WITH picked AS (
    SELECT j.id FROM app.tender_jobs j
     WHERE j.status = 'running' AND j.lease_expires_at < now()
       AND j.attempt_count >= j.max_attempts
     ORDER BY j.lease_expires_at, j.id
     LIMIT 1 FOR UPDATE SKIP LOCKED)
  UPDATE app.tender_jobs j
     SET status = 'failed', finished_at = now(),
         error_message = '任务处理超时且重试次数已用完'
    FROM picked WHERE j.id = picked.id
  RETURNING j.id, j.tenant_id;
$$;

REVOKE ALL ON FUNCTION app.dequeue_tender_job(text, integer), app.reap_one_expired_tender_job() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.dequeue_tender_job(text, integer), app.reap_one_expired_tender_job() TO app_worker;
RESET ROLE;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

-- migrate:down

REVOKE UPDATE (outline_json) ON app.projects FROM app_worker;
SET LOCAL ROLE job_dequeuer;
DROP FUNCTION app.reap_one_expired_tender_job();
DROP FUNCTION app.dequeue_tender_job(text, integer);
RESET ROLE;

DROP TABLE app.tender_jobs;
DROP FUNCTION app.tender_jobs_before_update();
DROP FUNCTION app.tender_jobs_before_insert();
