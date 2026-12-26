-- 第 8 批：F3 后台任务通道补丁
--   1. review_jobs 新增启动任务类型 'prepare_run'（目标为 run_id）：Web 发起检查只建 1 条启动任务，
--      Worker 接手后先建 document_pages 与 parse_page，页全终态后再建 check_checkpoint / check_quotes。
--      （解决 app_web 无权写 document_pages 与 dequeue 按不可变 created_at 排序导致的调度死循环）
--   2. 拆分 app.reap_one_expired_review_job()：把「租约过期且重试耗尽」的回收从出队函数里拆出，
--      让 Worker 在同一事务内判 failed 并补写 fast_fail / check_failed 及收尾 review_runs，杜绝僵尸检查。

-- migrate:up

-- 1. 允许 'prepare_run' 任务类型，并在完成前校验里要求 prepare_run（若存在）必须 succeeded
ALTER TABLE app.review_jobs DROP CONSTRAINT review_jobs_job_type_check;
ALTER TABLE app.review_jobs ADD CONSTRAINT review_jobs_job_type_check
  CHECK (job_type IN ('prepare_run', 'parse_page', 'check_checkpoint', 'check_quotes'));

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

-- 2. dequeue_review_job 不再静默判 failed；改为由同级的 reap_one_expired_review_job() 显式回收并返回给 Worker 处理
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

CREATE FUNCTION app.reap_one_expired_review_job()
RETURNS TABLE (job_id uuid, tenant_id uuid)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  RETURN QUERY
  WITH expired AS (
    SELECT j.id
      FROM app.review_jobs j
     WHERE j.status = 'leased'
       AND j.lease_expires_at < now()
       AND j.attempt_count >= j.max_attempts
     ORDER BY j.lease_expires_at, j.id
     LIMIT 1
       FOR UPDATE SKIP LOCKED)
  UPDATE app.review_jobs j
     SET status        = 'failed',
         error_message = '租约超时且重试次数已用完（最后领取者：' || j.worker_id || '）'
    FROM expired
   WHERE j.id = expired.id
  RETURNING j.id, j.tenant_id;
END
$$;

REVOKE ALL ON FUNCTION app.reap_one_expired_review_job() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.reap_one_expired_review_job() TO app_worker;
GRANT CREATE ON SCHEMA app TO job_dequeuer;
ALTER FUNCTION app.reap_one_expired_review_job() OWNER TO job_dequeuer;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

-- migrate:down

GRANT CREATE ON SCHEMA app TO job_dequeuer;
SET LOCAL ROLE job_dequeuer;
DROP FUNCTION app.reap_one_expired_review_job();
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

  -- 先回收：租约已过期、重试次数也用完的任务，判为失败，不再派发
  UPDATE app.review_jobs j
     SET status = 'failed', error_message = '租约超时且重试次数已用完（最后领取者：' || j.worker_id || '）'
   WHERE j.status = 'leased' AND j.lease_expires_at < now() AND j.attempt_count >= j.max_attempts;

  -- 再领取：最早的一条「待领取」或「租约已过期还能重试」的任务；SKIP LOCKED 让多个 Worker 同时领时互不等待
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

CREATE OR REPLACE FUNCTION app.assert_review_run_complete(r app.review_runs) RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  bad text;
BEGIN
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

  SELECT j.job_type || ' / ' || j.status INTO bad
    FROM app.review_jobs j
   WHERE j.tenant_id = r.tenant_id AND j.run_id = r.id AND j.status NOT IN ('succeeded', 'failed')
   LIMIT 1;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION '不能完成：还有任务没结束或已被取消（%）', bad;
  END IF;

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

ALTER TABLE app.review_jobs DROP CONSTRAINT review_jobs_job_type_check;
ALTER TABLE app.review_jobs ADD CONSTRAINT review_jobs_job_type_check
  CHECK (job_type IN ('parse_page', 'check_checkpoint', 'check_quotes'));
