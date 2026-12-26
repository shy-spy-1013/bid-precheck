-- 第 9 批：重试指数退避（available_at）与按租户公平调度（dispatched_at · Schema P0-3 队列侧）
--   1. review_jobs 新增 available_at：任务失败重排队时写入「最早可再被领取时间」，不靠 Worker 线程 sleep 占槽位。
--   2. review_jobs 新增 dispatched_at：仅出队函数在领活时写入 clock_timestamp()，配合活跃在途数实现跨租户公平调度。
--   3. app.dequeue_review_job() 升级为按租户四级公平序：
--      ① 活跃未过期 leased 数量最少优先（多 Worker 并发分摊）
--      ② 该租户历史最近 dispatched_at 最早优先（NULL 从未派发最先，单 Worker/快任务严格轮询不饿死小租户）
--      ③ 该租户最早可领任务 created_at ASC
--      ④ tenant_id ASC
--      租户内部仍按 (created_at, id) 先来后到，严守决策 2（job_dequeuer 只碰 app.review_jobs 一张表、无 BYPASSRLS、仅返 (job_id, tenant_id)）。

-- migrate:up

ALTER TABLE app.review_jobs
  ADD COLUMN available_at timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN dispatched_at timestamptz;

CREATE INDEX review_jobs_tenant_ready_idx
  ON app.review_jobs (tenant_id, created_at, id)
  WHERE status IN ('pending', 'leased');

CREATE INDEX review_jobs_tenant_dispatched_idx
  ON app.review_jobs (tenant_id, dispatched_at DESC)
  WHERE dispatched_at IS NOT NULL;

GRANT UPDATE (available_at) ON app.review_jobs TO app_worker;
GRANT UPDATE (available_at, dispatched_at) ON app.review_jobs TO job_dequeuer;

CREATE OR REPLACE FUNCTION app.review_jobs_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  r  app.review_runs%ROWTYPE;
  ok boolean;
BEGIN
  IF NEW.status <> 'pending'
     OR NEW.attempt_count <> 0
     OR NEW.worker_id IS NOT NULL
     OR NEW.lease_expires_at IS NOT NULL
     OR NEW.dispatched_at IS NOT NULL THEN
    RAISE EXCEPTION '新建的任务只能是待领取（pending），且没有领取记录';
  END IF;

  SELECT * INTO r FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
  IF r.id IS NULL THEN
    RAISE EXCEPTION '找不到这次检查（不存在，或不属于当前租户）：run_id=%', NEW.run_id;
  ELSIF r.status NOT IN ('queued', 'running') THEN
    RAISE EXCEPTION '检查已经是 % 状态，不能再加任务', r.status;
  END IF;

  ok := CASE NEW.job_type
    WHEN 'prepare_run' THEN NEW.target_id = r.id
    WHEN 'parse_page' THEN EXISTS (
      SELECT 1 FROM app.document_pages p JOIN app.documents d ON d.tenant_id = p.tenant_id AND d.id = p.document_id
       WHERE p.tenant_id = NEW.tenant_id AND p.id = NEW.target_id AND d.batch_id = r.bid_batch_id)
    WHEN 'check_checkpoint' THEN EXISTS (
      SELECT 1 FROM app.checkpoints c
       WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.target_id
         AND c.checkpoint_set_id = r.checkpoint_set_id AND c.status <> 'deprecated')
    WHEN 'check_quotes' THEN NEW.target_id = r.bid_batch_id
  END;
  IF NOT ok THEN
    RAISE EXCEPTION '任务目标不属于这次检查（%）：target_id=%', NEW.job_type, NEW.target_id;
  END IF;

  RETURN NEW;
END
$$;

GRANT CREATE ON SCHEMA app TO job_dequeuer;
SET LOCAL ROLE job_dequeuer;
CREATE OR REPLACE FUNCTION app.dequeue_review_job(p_worker_id text, p_lease_seconds integer DEFAULT 300)
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  cand_tenant uuid;
BEGIN
  IF p_worker_id IS NULL OR btrim(p_worker_id) = '' THEN
    RAISE EXCEPTION '领任务必须带 Worker 编号';
  END IF;
  IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 3600 THEN
    RAISE EXCEPTION '租约时长必须在 10–3600 秒之间，实际为 %', p_lease_seconds;
  END IF;

  FOR cand_tenant IN
    WITH ready AS (
      SELECT j.tenant_id, j.created_at
        FROM app.review_jobs j
       WHERE ((j.status = 'pending' AND j.available_at <= now())
              OR (j.status = 'leased' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
    ),
    tenant_stats AS (
      SELECT r.tenant_id,
             min(r.created_at) AS oldest_ready_at,
             (SELECT count(*)
                FROM app.review_jobs l
               WHERE l.tenant_id = r.tenant_id
                 AND l.status = 'leased'
                 AND l.lease_expires_at >= now()) AS active_leased,
             (SELECT max(d.dispatched_at)
                FROM app.review_jobs d
               WHERE d.tenant_id = r.tenant_id
                 AND d.dispatched_at IS NOT NULL) AS last_dispatched_at
        FROM ready r
       GROUP BY r.tenant_id
    )
    SELECT ts.tenant_id
      FROM tenant_stats ts
     ORDER BY ts.active_leased ASC,
              ts.last_dispatched_at ASC NULLS FIRST,
              ts.oldest_ready_at ASC,
              ts.tenant_id ASC
  LOOP
    RETURN QUERY
    WITH picked AS (
      SELECT j.id
        FROM app.review_jobs j
       WHERE j.tenant_id = cand_tenant
         AND ((j.status = 'pending' AND j.available_at <= now())
              OR (j.status = 'leased' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
       ORDER BY j.created_at, j.id
       LIMIT 1
         FOR UPDATE SKIP LOCKED)
    UPDATE app.review_jobs j
       SET status           = 'leased',
           worker_id        = p_worker_id,
           lease_expires_at = now() + make_interval(secs => p_lease_seconds),
           heartbeat_at     = now(),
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
RESET ROLE;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

-- migrate:down

GRANT CREATE ON SCHEMA app TO job_dequeuer;
SET LOCAL ROLE job_dequeuer;
CREATE OR REPLACE FUNCTION app.dequeue_review_job(p_worker_id text, p_lease_seconds integer DEFAULT 300)
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF p_worker_id IS NULL OR btrim(p_worker_id) = '' THEN
    RAISE EXCEPTION '领任务必须带 Worker 编号';
  END IF;
  IF p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 3600 THEN
    RAISE EXCEPTION '租约时长必须在 10–3600 秒之间，实际为 %', p_lease_seconds;
  END IF;

  RETURN QUERY
  WITH picked AS (
    SELECT j.id
      FROM app.review_jobs j
     WHERE (j.status = 'pending' OR (j.status = 'leased' AND j.lease_expires_at < now()))
       AND j.attempt_count < j.max_attempts
     ORDER BY j.created_at, j.id
     LIMIT 1
       FOR UPDATE SKIP LOCKED)
  UPDATE app.review_jobs j
     SET status           = 'leased',
         worker_id        = p_worker_id,
         lease_expires_at = now() + make_interval(secs => p_lease_seconds),
         heartbeat_at     = now(),
         attempt_count    = j.attempt_count + 1
    FROM picked
   WHERE j.id = picked.id
  RETURNING j.id, j.tenant_id;
END
$$;
RESET ROLE;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

CREATE OR REPLACE FUNCTION app.review_jobs_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  r  app.review_runs%ROWTYPE;
  ok boolean;
BEGIN
  IF NEW.status <> 'pending' OR NEW.attempt_count <> 0 OR NEW.worker_id IS NOT NULL OR NEW.lease_expires_at IS NOT NULL THEN
    RAISE EXCEPTION '新建的任务只能是待领取（pending），且没有领取记录';
  END IF;

  SELECT * INTO r FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
  IF r.id IS NULL THEN
    RAISE EXCEPTION '找不到这次检查（不存在，或不属于当前租户）：run_id=%', NEW.run_id;
  ELSIF r.status NOT IN ('queued', 'running') THEN
    RAISE EXCEPTION '检查已经是 % 状态，不能再加任务', r.status;
  END IF;

  ok := CASE NEW.job_type
    WHEN 'prepare_run' THEN NEW.target_id = r.id
    WHEN 'parse_page' THEN EXISTS (
      SELECT 1 FROM app.document_pages p JOIN app.documents d ON d.tenant_id = p.tenant_id AND d.id = p.document_id
       WHERE p.tenant_id = NEW.tenant_id AND p.id = NEW.target_id AND d.batch_id = r.bid_batch_id)
    WHEN 'check_checkpoint' THEN EXISTS (
      SELECT 1 FROM app.checkpoints c
       WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.target_id
         AND c.checkpoint_set_id = r.checkpoint_set_id AND c.status <> 'deprecated')
    WHEN 'check_quotes' THEN NEW.target_id = r.bid_batch_id
  END;
  IF NOT ok THEN
    RAISE EXCEPTION '任务目标不属于这次检查（%）：target_id=%', NEW.job_type, NEW.target_id;
  END IF;

  RETURN NEW;
END
$$;

REVOKE UPDATE (available_at, dispatched_at) ON app.review_jobs FROM job_dequeuer;
REVOKE UPDATE (available_at) ON app.review_jobs FROM app_worker;

DROP INDEX app.review_jobs_tenant_dispatched_idx;
DROP INDEX app.review_jobs_tenant_ready_idx;

ALTER TABLE app.review_jobs
  DROP COLUMN dispatched_at,
  DROP COLUMN available_at;
