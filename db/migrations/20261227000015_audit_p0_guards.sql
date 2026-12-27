-- migrate:up
ALTER TABLE app.checkpoint_sets
  ADD COLUMN tender_switches_json jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(tender_switches_json) = 'object'),
  ADD COLUMN quote_requirement text NOT NULL DEFAULT 'required'
    CHECK (quote_requirement IN ('required','not_applicable','unknown'));
GRANT UPDATE (tender_switches_json, quote_requirement) ON app.checkpoint_sets TO app_web;
ALTER TABLE app.addendum_proposals ADD COLUMN base_lock_version integer;

CREATE OR REPLACE FUNCTION app.checkpoint_sets_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  -- 独占咨询锁：和「改要点 / 改限价」互相等待，防止一边锁定一边又改了要点
  PERFORM pg_advisory_xact_lock(app.lock_key('checkpoint_sets.content', OLD.id));

  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.version_no, NEW.source_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.version_no, OLD.source_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '要点表版本的项目、版本号、来源批次不能修改：checkpoint_set_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('locked', 'frozen_unlocked') THEN
    IF NEW.status <> 'superseded'
       OR (NEW.tender_switches_json, NEW.quote_requirement,
           NEW.quote_correction_rules_json, NEW.locked_by, NEW.locked_at, NEW.lock_version)
          IS DISTINCT FROM (OLD.tender_switches_json, OLD.quote_requirement,
           OLD.quote_correction_rules_json, OLD.locked_by, OLD.locked_at, OLD.lock_version) THEN
      RAISE EXCEPTION '要点表第 % 版已经是 % 状态，只能整体转为 superseded（被新版本取代），不能修改内容', OLD.version_no, OLD.status;
    END IF;
  ELSIF OLD.status = 'superseded' THEN
    RAISE EXCEPTION '要点表第 % 版已被新版本取代，不能再修改', OLD.version_no;
  ELSIF NEW.status = 'locked' THEN
    -- 草稿 → 锁定
    IF NOT EXISTS (SELECT 1 FROM app.checkpoints
                    WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status <> 'deprecated') THEN
      RAISE EXCEPTION '要点表第 % 版没有任何有效要点，不能锁定', OLD.version_no;
    END IF;
    IF EXISTS (SELECT 1 FROM app.checkpoints
                WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status = 'pending') THEN
      RAISE EXCEPTION '要点表第 % 版还有未确认的要点，不能锁定', OLD.version_no;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION app.addendum_proposals_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  b_type   text;
  b_status text;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'parsing' THEN
      RAISE EXCEPTION '新建的招标变更提案只能是 parsing（解析中），实际为 %', NEW.status;
    END IF;
    SELECT batch_type, status INTO b_type, b_status
      FROM app.document_batches WHERE tenant_id = NEW.tenant_id AND id = NEW.addendum_batch_id;
    IF b_type IS DISTINCT FROM 'addendum' OR b_status IS DISTINCT FROM 'sealed' THEN
      RAISE EXCEPTION '招标变更提案只能来自已封存的招标变更批次（这个批次是 % / %）', b_type, b_status;
    END IF;
    RETURN NEW;
  END IF;

  -- UPDATE
  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.base_checkpoint_set_id, NEW.base_lock_version, NEW.addendum_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.base_checkpoint_set_id, OLD.base_lock_version, OLD.addendum_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '招标变更提案的项目、基础版本、来源批次不能修改：proposal_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('applied', 'rejected') THEN
    -- 已生效 / 已驳回：只允许结标清理把变更内容置空
    IF NEW.diff_items_json IS NOT NULL
       OR (NEW.status, NEW.confirmed_by, NEW.confirmed_at) IS DISTINCT FROM (OLD.status, OLD.confirmed_by, OLD.confirmed_at) THEN
      RAISE EXCEPTION '招标变更提案已经是 % 状态，只能在结标清理时清空变更内容', OLD.status;
    END IF;
  ELSIF NOT ((OLD.status = 'parsing'         AND NEW.status IN ('parsing', 'pending_confirm', 'rejected'))
          OR (OLD.status = 'pending_confirm' AND NEW.status IN ('pending_confirm', 'applied', 'rejected'))) THEN
    RAISE EXCEPTION '招标变更提案不能从 % 变成 %', OLD.status, NEW.status;
  END IF;

  RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION app.assert_review_run_complete(r app.review_runs) RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  bad text;
BEGIN
  -- ① 全页终态：投标批次里每个文件的每一页都有解析记录，且都是 ok 或 fast_fail
  SELECT d.file_name INTO bad
    FROM app.documents d
   WHERE d.tenant_id = r.tenant_id AND d.batch_id = r.bid_batch_id
     AND d.page_count <> (SELECT count(*) FROM app.document_pages p
                           WHERE p.tenant_id = d.tenant_id AND p.document_id = d.id
                             AND p.parse_status IN ('ok', 'fast_fail'))
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：「%」还有页面没解析完（全页终态）', bad;
  END IF;

  -- ② 全有效要点建单完整：每条没作废的要点都恰好有 1 个核查任务（唯一约束保证不会多），且有报价核查任务
  SELECT c.code INTO bad
    FROM app.checkpoints c
   WHERE c.tenant_id = r.tenant_id AND c.checkpoint_set_id = r.checkpoint_set_id AND c.status <> 'deprecated'
     AND NOT EXISTS (SELECT 1 FROM app.review_jobs j
                      WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
                        AND j.job_type = 'check_checkpoint' AND j.target_id = c.id)
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：有效要点 % 没有建核查任务（漏建）', bad;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM app.review_jobs j
                  WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.job_type = 'check_quotes') THEN
    RAISE EXCEPTION '不能完成：没有建报价核查任务（check_quotes）';
  END IF;

  -- ③ 任务全部结束，且不许有已取消的任务混进「完成」（P0-a）
  SELECT j.job_type || ' / ' || j.status INTO bad
    FROM app.review_jobs j
   WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.status NOT IN ('succeeded', 'failed')
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：还有任务没结束或已被取消（%）', bad;
  END IF;

  -- 若有启动任务 prepare_run，它必须处于 succeeded（失败不能算完成）
  IF EXISTS (SELECT 1 FROM app.review_jobs j
              WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
                AND j.job_type = 'prepare_run' AND j.status <> 'succeeded') THEN
    RAISE EXCEPTION '不能完成：初始化任务（prepare_run）未成功';
  END IF;

  -- ④a 失败的要点核查任务，必须已生成对应的「系统未完成核查」问题：原要点是红线的标 red，其余标 need_human
  SELECT c.code INTO bad
    FROM app.review_jobs j
    JOIN app.checkpoints c ON c.tenant_id = j.tenant_id AND c.id = j.target_id
   WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
     AND j.job_type = 'check_checkpoint' AND j.status = 'failed'
     AND NOT EXISTS (SELECT 1 FROM app.review_findings f
                      WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id AND f.checkpoint_id = c.id
                        AND f.finding_type = 'check_failed'
                        AND f.level = CASE WHEN c.severity = 'red' THEN 'red' ELSE 'need_human' END)
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：要点 % 核查失败，但没有生成对应级别的「系统未完成核查」问题', bad;
  END IF;

  -- ④a 报价核查任务整体失败，或 ④b 开标一览表总价没提取成功（包括应当有限价校验的分包一个合格总价都没提到）：
  --    必须已生成一条红灯「系统未完成核查」的全局问题（不挂要点）
  IF (EXISTS (SELECT 1 FROM app.review_jobs j
               WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.job_type = 'check_quotes' AND j.status = 'failed')
      OR EXISTS (SELECT 1 FROM app.quote_items q
                  WHERE q.tenant_id = r.tenant_id AND q.run_id = r.id
                    AND q.row_type IN ('grand_total', 'lot_total') AND q.extract_status <> 'ok')
      OR (EXISTS (SELECT 1 FROM app.checkpoint_sets s
                   WHERE s.tenant_id = r.tenant_id AND s.id = r.checkpoint_set_id
                     AND s.quote_requirement <> 'not_applicable')
          AND NOT EXISTS (SELECT 1 FROM app.quote_items q
                           WHERE q.tenant_id = r.tenant_id AND q.run_id = r.id
                             AND q.source_table_type = 'bid_summary'
                             AND q.row_type IN ('grand_total','lot_total') AND q.extract_status = 'ok'))
      OR EXISTS (SELECT 1 FROM app.tender_lot_limits l
                  WHERE l.tenant_id = r.tenant_id AND l.checkpoint_set_id = r.checkpoint_set_id
                    AND (COALESCE(l.max_ceiling_price, l.budget_amount) IS NOT NULL
                         OR l.min_abnormal_price IS NOT NULL OR jsonb_array_length(l.unit_price_limits_json) > 0)
                    AND NOT EXISTS (SELECT 1 FROM app.quote_items q
                                     WHERE q.tenant_id = r.tenant_id AND q.run_id = r.id AND q.lot_code = l.lot_code
                                       AND q.source_table_type = 'bid_summary'
                                       AND q.row_type IN ('grand_total', 'lot_total') AND q.extract_status = 'ok')))
     AND NOT EXISTS (SELECT 1 FROM app.review_findings f
                      WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id AND f.checkpoint_id IS NULL
                        AND f.finding_type = 'check_failed' AND f.level = 'red') THEN
    RAISE EXCEPTION '不能完成：报价核查失败或开标一览表总价没提取成功，但没有生成红灯「系统未完成核查」问题';
  END IF;
END
$$;

CREATE TABLE app.purge_jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  project_id uuid NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','completed','failed')),
  attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
  worker_id text,
  lease_expires_at timestamptz,
  heartbeat_at timestamptz,
  available_at timestamptz NOT NULL DEFAULT now(),
  dispatched_at timestamptz,
  receipt_json jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(receipt_json) = 'object'),
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz,
  finished_at timestamptz,
  FOREIGN KEY (tenant_id, project_id) REFERENCES app.projects(tenant_id,id),
  CHECK (attempt_count <= max_attempts),
  CONSTRAINT purge_jobs_finish_check CHECK ((status IN ('completed','failed')) = (finished_at IS NOT NULL)),
  CHECK (status <> 'pending' OR (worker_id IS NULL AND lease_expires_at IS NULL)),
  CHECK (status <> 'running' OR (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
  CHECK (status <> 'completed' OR receipt_json @> '{"verified_zero_residuals":true}')
);
CREATE UNIQUE INDEX purge_jobs_active ON app.purge_jobs(tenant_id, project_id)
  WHERE status IN ('pending','running');
CREATE INDEX purge_jobs_latest ON app.purge_jobs(tenant_id, project_id, created_at DESC, id DESC);

ALTER TABLE app.purge_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.purge_jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.purge_jobs FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id()) WITH CHECK (tenant_id = app.current_tenant_id());
CREATE POLICY dequeuer_all ON app.purge_jobs FOR ALL TO job_dequeuer USING (true) WITH CHECK (true);

CREATE FUNCTION app.purge_jobs_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' OR NEW.attempt_count <> 0 OR NEW.worker_id IS NOT NULL
       OR NEW.lease_expires_at IS NOT NULL OR NEW.heartbeat_at IS NOT NULL
       OR NEW.dispatched_at IS NOT NULL OR NEW.started_at IS NOT NULL OR NEW.finished_at IS NOT NULL
       OR NEW.available_at <> now() OR NEW.created_at <> now()
       OR NEW.receipt_json <> '{}'::jsonb OR NEW.last_error IS NOT NULL THEN
      RAISE EXCEPTION '新清理任务必须排队，不能预填调度、回执或错误信息';
    END IF;
    PERFORM 1 FROM app.projects WHERE tenant_id=NEW.tenant_id AND id=NEW.project_id
      AND purged_at IS NOT NULL FOR SHARE;
    IF NOT FOUND THEN
      RAISE EXCEPTION '只能为已标记结标清理的项目创建任务';
    END IF;
    NEW.created_at := statement_timestamp();
    RETURN NEW;
  END IF;
  IF (NEW.id,NEW.tenant_id,NEW.project_id,NEW.created_at)
     IS DISTINCT FROM (OLD.id,OLD.tenant_id,OLD.project_id,OLD.created_at) THEN
    RAISE EXCEPTION '不能修改任务标识、归属或创建时间';
  END IF;
  IF OLD.status IN ('completed','failed') THEN
    RAISE EXCEPTION '已结束的清理任务不能再修改';
  END IF;
  IF OLD.status = 'pending' AND (NEW.status <> 'running' OR current_user = 'app_worker') THEN
    RAISE EXCEPTION '排队任务必须通过出队函数领取';
  END IF;
  IF OLD.status = 'running' AND NEW.status = 'running'
     AND (NEW.worker_id,NEW.attempt_count) IS DISTINCT FROM (OLD.worker_id,OLD.attempt_count)
     AND (OLD.lease_expires_at >= now() OR current_user = 'app_worker') THEN
    RAISE EXCEPTION '租约未过期或未通过出队函数，不能抢占';
  END IF;
  IF NEW.status = 'pending' AND NEW.attempt_count >= NEW.max_attempts THEN
    RAISE EXCEPTION '重试次数已用完，不能重新排队';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER purge_jobs_guard BEFORE INSERT OR UPDATE ON app.purge_jobs
  FOR EACH ROW EXECUTE FUNCTION app.purge_jobs_guard();

GRANT SELECT, INSERT (tenant_id, project_id) ON app.purge_jobs TO app_web;
GRANT SELECT, UPDATE (status, worker_id, lease_expires_at, heartbeat_at, available_at,
  receipt_json, last_error, started_at, finished_at) ON app.purge_jobs TO app_worker;
GRANT SELECT, UPDATE (status, worker_id, lease_expires_at, heartbeat_at, started_at,
  finished_at, dispatched_at, attempt_count, last_error) ON app.purge_jobs TO job_dequeuer;

GRANT CREATE ON SCHEMA app TO job_dequeuer;
SET LOCAL ROLE job_dequeuer;
CREATE FUNCTION app.dequeue_purge_job(p_worker_id text, p_lease_seconds integer DEFAULT 300)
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
        FROM app.purge_jobs j
       WHERE ((j.status = 'pending' AND j.available_at <= now())
              OR (j.status = 'running' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
    ),
    tenant_stats AS (
      SELECT r.tenant_id,
             min(r.created_at) AS oldest_ready_at,
             (SELECT count(*)
                FROM app.purge_jobs l
               WHERE l.tenant_id = r.tenant_id
                 AND l.status = 'running'
                 AND l.lease_expires_at >= now()) AS active_running,
             (SELECT max(d.dispatched_at)
                FROM app.purge_jobs d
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
        FROM app.purge_jobs j
       WHERE j.tenant_id = cand_tenant
         AND ((j.status = 'pending' AND j.available_at <= now())
              OR (j.status = 'running' AND j.lease_expires_at < now()))
         AND j.attempt_count < j.max_attempts
       ORDER BY j.created_at, j.id
       LIMIT 1
         FOR UPDATE SKIP LOCKED)
    UPDATE app.purge_jobs j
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

CREATE FUNCTION app.reap_one_expired_purge_job()
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
  WITH picked AS (
    SELECT j.id FROM app.purge_jobs j
     WHERE j.status = 'running' AND j.lease_expires_at < now()
       AND j.attempt_count >= j.max_attempts
     ORDER BY j.lease_expires_at, j.id
     LIMIT 1 FOR UPDATE SKIP LOCKED)
  UPDATE app.purge_jobs j
     SET status = 'failed', finished_at = now(),
         last_error = '任务处理超时且重试次数已用完'
    FROM picked WHERE j.id = picked.id
  RETURNING j.id, j.tenant_id;
$$;

REVOKE ALL ON FUNCTION app.dequeue_purge_job(text, integer), app.reap_one_expired_purge_job() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.dequeue_purge_job(text, integer), app.reap_one_expired_purge_job() TO app_worker;
RESET ROLE;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

-- migrate:down

SET LOCAL ROLE job_dequeuer;
DROP FUNCTION app.reap_one_expired_purge_job();
DROP FUNCTION app.dequeue_purge_job(text, integer);
RESET ROLE;

DROP TABLE app.purge_jobs;
DROP FUNCTION app.purge_jobs_guard();

CREATE OR REPLACE FUNCTION app.checkpoint_sets_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  -- 独占咨询锁：和「改要点 / 改限价」互相等待，防止一边锁定一边又改了要点
  PERFORM pg_advisory_xact_lock(app.lock_key('checkpoint_sets.content', OLD.id));

  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.version_no, NEW.source_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.version_no, OLD.source_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '要点表版本的项目、版本号、来源批次不能修改：checkpoint_set_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('locked', 'frozen_unlocked') THEN
    IF NEW.status <> 'superseded'
       OR (NEW.quote_correction_rules_json, NEW.locked_by, NEW.locked_at, NEW.lock_version)
          IS DISTINCT FROM (OLD.quote_correction_rules_json, OLD.locked_by, OLD.locked_at, OLD.lock_version) THEN
      RAISE EXCEPTION '要点表第 % 版已经是 % 状态，只能整体转为 superseded（被新版本取代），不能修改内容', OLD.version_no, OLD.status;
    END IF;
  ELSIF OLD.status = 'superseded' THEN
    RAISE EXCEPTION '要点表第 % 版已被新版本取代，不能再修改', OLD.version_no;
  ELSIF NEW.status = 'locked' THEN
    -- 草稿 → 锁定
    IF NOT EXISTS (SELECT 1 FROM app.checkpoints
                    WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status <> 'deprecated') THEN
      RAISE EXCEPTION '要点表第 % 版没有任何有效要点，不能锁定', OLD.version_no;
    END IF;
    IF EXISTS (SELECT 1 FROM app.checkpoints
                WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status = 'pending') THEN
      RAISE EXCEPTION '要点表第 % 版还有未确认的要点，不能锁定', OLD.version_no;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION app.addendum_proposals_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  b_type   text;
  b_status text;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'parsing' THEN
      RAISE EXCEPTION '新建的招标变更提案只能是 parsing（解析中），实际为 %', NEW.status;
    END IF;
    SELECT batch_type, status INTO b_type, b_status
      FROM app.document_batches WHERE tenant_id = NEW.tenant_id AND id = NEW.addendum_batch_id;
    IF b_type IS DISTINCT FROM 'addendum' OR b_status IS DISTINCT FROM 'sealed' THEN
      RAISE EXCEPTION '招标变更提案只能来自已封存的招标变更批次（这个批次是 % / %）', b_type, b_status;
    END IF;
    RETURN NEW;
  END IF;

  -- UPDATE
  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.base_checkpoint_set_id, NEW.addendum_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.base_checkpoint_set_id, OLD.addendum_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '招标变更提案的项目、基础版本、来源批次不能修改：proposal_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('applied', 'rejected') THEN
    -- 已生效 / 已驳回：只允许结标清理把变更内容置空
    IF NEW.diff_items_json IS NOT NULL
       OR (NEW.status, NEW.confirmed_by, NEW.confirmed_at) IS DISTINCT FROM (OLD.status, OLD.confirmed_by, OLD.confirmed_at) THEN
      RAISE EXCEPTION '招标变更提案已经是 % 状态，只能在结标清理时清空变更内容', OLD.status;
    END IF;
  ELSIF NOT ((OLD.status = 'parsing'         AND NEW.status IN ('parsing', 'pending_confirm', 'rejected'))
          OR (OLD.status = 'pending_confirm' AND NEW.status IN ('pending_confirm', 'applied', 'rejected'))) THEN
    RAISE EXCEPTION '招标变更提案不能从 % 变成 %', OLD.status, NEW.status;
  END IF;

  RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION app.assert_review_run_complete(r app.review_runs) RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  bad text;
BEGIN
  -- ① 全页终态：投标批次里每个文件的每一页都有解析记录，且都是 ok 或 fast_fail
  SELECT d.file_name INTO bad
    FROM app.documents d
   WHERE d.tenant_id = r.tenant_id AND d.batch_id = r.bid_batch_id
     AND d.page_count <> (SELECT count(*) FROM app.document_pages p
                           WHERE p.tenant_id = d.tenant_id AND p.document_id = d.id
                             AND p.parse_status IN ('ok', 'fast_fail'))
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：「%」还有页面没解析完（全页终态）', bad;
  END IF;

  -- ② 全有效要点建单完整：每条没作废的要点都恰好有 1 个核查任务（唯一约束保证不会多），且有报价核查任务
  SELECT c.code INTO bad
    FROM app.checkpoints c
   WHERE c.tenant_id = r.tenant_id AND c.checkpoint_set_id = r.checkpoint_set_id AND c.status <> 'deprecated'
     AND NOT EXISTS (SELECT 1 FROM app.review_jobs j
                      WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
                        AND j.job_type = 'check_checkpoint' AND j.target_id = c.id)
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：有效要点 % 没有建核查任务（漏建）', bad;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM app.review_jobs j
                  WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.job_type = 'check_quotes') THEN
    RAISE EXCEPTION '不能完成：没有建报价核查任务（check_quotes）';
  END IF;

  -- ③ 任务全部结束，且不许有已取消的任务混进「完成」（P0-a）
  SELECT j.job_type || ' / ' || j.status INTO bad
    FROM app.review_jobs j
   WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.status NOT IN ('succeeded', 'failed')
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：还有任务没结束或已被取消（%）', bad;
  END IF;

  -- 若有启动任务 prepare_run，它必须处于 succeeded（失败不能算完成）
  IF EXISTS (SELECT 1 FROM app.review_jobs j
              WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
                AND j.job_type = 'prepare_run' AND j.status <> 'succeeded') THEN
    RAISE EXCEPTION '不能完成：初始化任务（prepare_run）未成功';
  END IF;

  -- ④a 失败的要点核查任务，必须已生成对应的「系统未完成核查」问题：原要点是红线的标 red，其余标 need_human
  SELECT c.code INTO bad
    FROM app.review_jobs j
    JOIN app.checkpoints c ON c.tenant_id = j.tenant_id AND c.id = j.target_id
   WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id
     AND j.job_type = 'check_checkpoint' AND j.status = 'failed'
     AND NOT EXISTS (SELECT 1 FROM app.review_findings f
                      WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id AND f.checkpoint_id = c.id
                        AND f.finding_type = 'check_failed'
                        AND f.level = CASE WHEN c.severity = 'red' THEN 'red' ELSE 'need_human' END)
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：要点 % 核查失败，但没有生成对应级别的「系统未完成核查」问题', bad;
  END IF;

  -- ④a 报价核查任务整体失败，或 ④b 开标一览表总价没提取成功（包括应当有限价校验的分包一个合格总价都没提到）：
  --    必须已生成一条红灯「系统未完成核查」的全局问题（不挂要点）
  IF (EXISTS (SELECT 1 FROM app.review_jobs j
               WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.job_type = 'check_quotes' AND j.status = 'failed')
      OR EXISTS (SELECT 1 FROM app.quote_items q
                  WHERE q.tenant_id = r.tenant_id AND q.run_id = r.id
                    AND q.row_type IN ('grand_total', 'lot_total') AND q.extract_status <> 'ok')
      OR EXISTS (SELECT 1 FROM app.tender_lot_limits l
                  WHERE l.tenant_id = r.tenant_id AND l.checkpoint_set_id = r.checkpoint_set_id
                    AND l.max_ceiling_price IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM app.quote_items q
                                     WHERE q.tenant_id = r.tenant_id AND q.run_id = r.id AND q.lot_code = l.lot_code
                                       AND q.row_type IN ('grand_total', 'lot_total') AND q.extract_status = 'ok')))
     AND NOT EXISTS (SELECT 1 FROM app.review_findings f
                      WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id AND f.checkpoint_id IS NULL
                        AND f.finding_type = 'check_failed' AND f.level = 'red') THEN
    RAISE EXCEPTION '不能完成：报价核查失败或开标一览表总价没提取成功，但没有生成红灯「系统未完成核查」问题';
  END IF;
END
$$;

ALTER TABLE app.addendum_proposals DROP COLUMN base_lock_version;
ALTER TABLE app.checkpoint_sets DROP COLUMN tender_switches_json, DROP COLUMN quote_requirement;
