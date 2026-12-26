-- 第 4 批：交标前检查（review_runs）、工作单元（review_jobs）、报价明细（quote_items）、问题清单（review_findings）
--         + 领任务函数（决策 2）+ 完成前四重校验（N1 + P0-a + P0-b + 要求 2）
-- 依据：Schema v1.8 第三节 B.8–B.10、第二节第 3 条、第六节决策 1 / 2 / 5、第五节对应负向用例。
-- 租户隔离沿用第 1 批写法；review_jobs 另有一条只给 job_dequeuer 的放行策略。

-- migrate:up

-- ============================================================
-- 1. review_runs：一次交标前检查
--    queued（排队）→ running（进行中）→ completed（完成）/ failed（失败）；排队、进行中都可以转为 cancelled（已取消）
-- ============================================================
CREATE TABLE app.review_runs (
  id                                  uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                           uuid          NOT NULL,
  project_id                          uuid          NOT NULL,
  is_drill                            boolean       NOT NULL,
  checkpoint_set_id                   uuid          NOT NULL,
  checkpoint_set_was_locked_at_submit boolean       NOT NULL,  -- 提交那一刻要点表是否已人工锁定；由触发器填写，之后永不可改
  bid_batch_id                        uuid          NOT NULL,
  entry_mode                          text          NOT NULL CHECK (entry_mode IN ('formal', 'skip_stage1', 'drill')),
  status                              text          NOT NULL DEFAULT 'queued'
                                                    CHECK (status IN ('queued', 'running', 'completed', 'cancelled', 'failed')),
  submitted_at                        timestamptz   NOT NULL DEFAULT now(),
  started_at                          timestamptz,
  finished_at                         timestamptz,
  cancel_requested_at                 timestamptz,
  cost_cny                            numeric(12,4) CHECK (cost_cny >= 0),
  FOREIGN KEY (tenant_id, project_id, is_drill)          REFERENCES app.projects (tenant_id, id, is_drill),
  FOREIGN KEY (tenant_id, project_id, checkpoint_set_id) REFERENCES app.checkpoint_sets (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, project_id, bid_batch_id)      REFERENCES app.document_batches (tenant_id, project_id, id),
  CHECK ((entry_mode = 'drill') = is_drill),             -- 演练项目只能做演练检查，正式项目不能做演练检查
  CHECK (status NOT IN ('running', 'completed') OR started_at IS NOT NULL),
  CHECK (status NOT IN ('completed', 'cancelled', 'failed') OR finished_at IS NOT NULL),
  CHECK (status <> 'cancelled' OR cancel_requested_at IS NOT NULL),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, project_id, id)
);

-- 双击防重：同一份投标文件同一时刻只能有 1 个排队或进行中的检查
CREATE UNIQUE INDEX review_runs_one_active_per_batch
  ON app.review_runs (tenant_id, bid_batch_id) WHERE status IN ('queued', 'running');

ALTER TABLE app.review_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.review_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.review_runs FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 发起检查：
--   投标批次必须是已封存的投标文件；要点表必须是当前版本（没被取代）；
--   正式检查要求要点表已锁定，「先不锁定直接检查」要求没锁定；
--   要点表还是草稿的，在同一事务里冻结为 frozen_unlocked（P0-c），并记下「提交时未锁定」。
CREATE FUNCTION app.review_runs_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  b_type   text;
  b_status text;
  set_st   text;
BEGIN
  IF NEW.status <> 'queued' OR NEW.started_at IS NOT NULL OR NEW.finished_at IS NOT NULL OR NEW.cancel_requested_at IS NOT NULL THEN
    RAISE EXCEPTION '新发起的检查只能是排队状态（queued），且不能带开始、结束、取消时间';
  END IF;
  NEW.submitted_at := now();

  SELECT batch_type, status INTO b_type, b_status
    FROM app.document_batches WHERE tenant_id = NEW.tenant_id AND id = NEW.bid_batch_id;
  IF b_type IS DISTINCT FROM 'bid' OR b_status IS DISTINCT FROM 'sealed' THEN
    RAISE EXCEPTION '检查只能针对已封存的投标文件批次（这个批次是 % / %）', b_type, b_status;
  END IF;

  -- 锁住要点表这一行，避免同时有人在锁定它
  SELECT status INTO set_st
    FROM app.checkpoint_sets WHERE tenant_id = NEW.tenant_id AND id = NEW.checkpoint_set_id
     FOR UPDATE;
  IF set_st IS NULL THEN
    RAISE EXCEPTION '找不到这个要点表版本（不存在，或不属于当前租户）：checkpoint_set_id=%', NEW.checkpoint_set_id;
  ELSIF set_st = 'superseded' THEN
    RAISE EXCEPTION '这个要点表版本已被新版本取代，请用当前版本发起检查';
  ELSIF NEW.entry_mode = 'formal' AND set_st <> 'locked' THEN
    RAISE EXCEPTION '正式检查要求要点表已人工锁定（当前 %）；不想锁定请选「先不锁定，直接检查」', set_st;
  ELSIF NEW.entry_mode = 'skip_stage1' AND set_st = 'locked' THEN
    RAISE EXCEPTION '要点表已经锁定，请用正式检查';
  END IF;

  NEW.checkpoint_set_was_locked_at_submit := (set_st = 'locked');  -- 不管客户端传什么，以数据库此刻的状态为准

  IF set_st = 'draft' THEN
    UPDATE app.checkpoint_sets SET status = 'frozen_unlocked'
     WHERE tenant_id = NEW.tenant_id AND id = NEW.checkpoint_set_id AND status = 'draft';
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER review_runs_before_insert
  BEFORE INSERT ON app.review_runs
  FOR EACH ROW EXECUTE FUNCTION app.review_runs_before_insert();

-- 完成前四重校验：缺一条就拒绝把状态改成 completed
CREATE FUNCTION app.assert_review_run_complete(r app.review_runs) RETURNS void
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

-- 检查状态流转与不可改字段
CREATE FUNCTION app.review_runs_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.is_drill, NEW.checkpoint_set_id, NEW.checkpoint_set_was_locked_at_submit,
      NEW.bid_batch_id, NEW.entry_mode, NEW.submitted_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.is_drill, OLD.checkpoint_set_id, OLD.checkpoint_set_was_locked_at_submit,
      OLD.bid_batch_id, OLD.entry_mode, OLD.submitted_at) THEN
    RAISE EXCEPTION '检查发起后，项目、要点表版本、投标批次、检查方式、「提交时是否已锁定」都不能修改：run_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('completed', 'cancelled', 'failed') THEN
    RAISE EXCEPTION '检查已经是 % 状态，不能再修改：run_id=%', OLD.status, OLD.id;
  END IF;

  IF NOT ((OLD.status = 'queued'  AND NEW.status IN ('queued', 'running', 'cancelled', 'failed'))
       OR (OLD.status = 'running' AND NEW.status IN ('running', 'completed', 'cancelled', 'failed'))) THEN
    RAISE EXCEPTION '检查不能从 % 变成 %', OLD.status, NEW.status;
  END IF;

  IF NEW.status = 'completed' THEN
    PERFORM app.assert_review_run_complete(NEW);
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER review_runs_before_update
  BEFORE UPDATE ON app.review_runs
  FOR EACH ROW EXECUTE FUNCTION app.review_runs_before_update();

-- ============================================================
-- 2. review_jobs：检查里的一个工作单元（解析一页 / 核查一条要点 / 核查报价）
--    pending（待领取）→ leased（已领取）→ succeeded / failed；已领取可退回待领取（重试）
--    只有检查已申请取消时，任务才能标成 cancelled
-- ============================================================
CREATE TABLE app.review_jobs (
  id               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid        NOT NULL,
  run_id           uuid        NOT NULL,
  job_type         text        NOT NULL CHECK (job_type IN ('parse_page', 'check_checkpoint', 'check_quotes')),
  target_id        uuid        NOT NULL,   -- 解析页：document_pages.id；核查要点：checkpoints.id；核查报价：投标批次 id
  status           text        NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'leased', 'succeeded', 'failed', 'cancelled')),
  attempt_count    integer     NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  max_attempts     integer     NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
  worker_id        text,
  lease_expires_at timestamptz,
  heartbeat_at     timestamptz,
  error_message    text,
  created_at       timestamptz NOT NULL DEFAULT now(),  -- 领任务按先来后到
  FOREIGN KEY (tenant_id, run_id) REFERENCES app.review_runs (tenant_id, id),
  UNIQUE (tenant_id, run_id, job_type, target_id),
  CHECK (attempt_count <= max_attempts),
  CHECK (status <> 'leased' OR (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
  CHECK (status <> 'failed' OR error_message IS NOT NULL)
);

-- 领任务时按「待领取 / 已领取」+ 先来后到找
CREATE INDEX review_jobs_dequeue_idx ON app.review_jobs (created_at) WHERE status IN ('pending', 'leased');

ALTER TABLE app.review_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.review_jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.review_jobs FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());
-- 决策 2：只给领任务函数的所有者 job_dequeuer 的放行策略。TO job_dequeuer 绝对不能省略（省略就对所有人放行）
CREATE POLICY dequeuer_all ON app.review_jobs FOR ALL TO job_dequeuer
  USING (true)
  WITH CHECK (true);

-- 新建任务：只能是待领取；所属检查必须还在排队或进行中；目标必须属于这次检查
CREATE FUNCTION app.review_jobs_before_insert() RETURNS trigger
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

CREATE TRIGGER review_jobs_before_insert
  BEFORE INSERT ON app.review_jobs
  FOR EACH ROW EXECUTE FUNCTION app.review_jobs_before_insert();

-- 修改任务：状态流转、租约不能被抢、取消必须先有取消申请
-- 注意：领任务函数以 job_dequeuer 身份执行，它只能读 review_jobs；所以只有「转为已取消」这一支才去查 review_runs
CREATE FUNCTION app.review_jobs_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  req timestamptz;
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.run_id, NEW.job_type, NEW.target_id, NEW.max_attempts, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.run_id, OLD.job_type, OLD.target_id, OLD.max_attempts, OLD.created_at) THEN
    RAISE EXCEPTION '任务的所属检查、类型、目标、最大重试次数不能修改：job_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('succeeded', 'failed', 'cancelled') THEN
    RAISE EXCEPTION '任务已经是 % 状态，不能再修改：job_id=%', OLD.status, OLD.id;
  END IF;

  IF NOT ((OLD.status = 'pending' AND NEW.status IN ('pending', 'leased', 'cancelled'))
       OR (OLD.status = 'leased'  AND NEW.status IN ('leased', 'pending', 'succeeded', 'failed', 'cancelled'))) THEN
    RAISE EXCEPTION '任务不能从 % 变成 %', OLD.status, NEW.status;
  END IF;

  IF OLD.status = 'leased' AND NEW.status = 'leased'
     AND NEW.worker_id IS DISTINCT FROM OLD.worker_id AND OLD.lease_expires_at >= now() THEN
    RAISE EXCEPTION '任务租约还没过期，不能被别的 Worker 领走：job_id=%', OLD.id;
  END IF;

  IF NEW.status = 'cancelled' THEN
    SELECT cancel_requested_at INTO req FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
    IF req IS NULL THEN
      RAISE EXCEPTION '这次检查没有申请取消，任务不能标成已取消：job_id=%', OLD.id;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER review_jobs_before_update
  BEFORE UPDATE ON app.review_jobs
  FOR EACH ROW EXECUTE FUNCTION app.review_jobs_before_update();

-- ============================================================
-- 3. 领任务函数（受控跨租户出队）
--    以 job_dequeuer 身份执行（SECURITY DEFINER），能跨租户看到 review_jobs，但只返回 (job_id, tenant_id)；
--    之后的心跳、写结果一律由 Worker 先 SET LOCAL app.tenant_id，再走普通租户隔离。
-- ============================================================
CREATE FUNCTION app.dequeue_review_job(p_worker_id text, p_lease_seconds integer DEFAULT 300)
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

-- 函数要归 job_dequeuer 所有。改所有者时，新所有者需要暂时有在 app 里建对象的权限，改完立刻收回。
-- （app_owner 能把所有者设为 job_dequeuer，靠的是建库脚本里的 GRANT job_dequeuer TO app_owner WITH INHERIT FALSE, SET TRUE）
GRANT SELECT, UPDATE (status, worker_id, lease_expires_at, heartbeat_at, attempt_count, error_message)
  ON app.review_jobs TO job_dequeuer;
REVOKE ALL ON FUNCTION app.dequeue_review_job(text, integer) FROM PUBLIC;   -- 默认所有人都能执行函数，先收回
GRANT EXECUTE ON FUNCTION app.dequeue_review_job(text, integer) TO app_worker; -- 只给 Worker
GRANT CREATE ON SCHEMA app TO job_dequeuer;
ALTER FUNCTION app.dequeue_review_job(text, integer) OWNER TO job_dequeuer;
REVOKE CREATE ON SCHEMA app FROM job_dequeuer;

-- ============================================================
-- 4. quote_items：从投标文件里提取的报价明细与总价（金额一律 NUMERIC，严禁用模糊匹配比金额）
--    只能在检查进行中写入；结标清理时整表删除
-- ============================================================
CREATE TABLE app.quote_items (
  id                uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid          NOT NULL,
  run_id            uuid          NOT NULL,
  lot_code          text          NOT NULL DEFAULT 'DEFAULT',
  source_table_type text          NOT NULL CHECK (source_table_type IN ('bid_summary', 'price_breakdown')),  -- 开标一览表 / 分项报价表
  row_type          text          NOT NULL CHECK (row_type IN ('detail', 'subtotal', 'lot_total', 'grand_total')),
  bid_doc_id        uuid          NOT NULL,
  page_no           integer       NOT NULL CHECK (page_no > 0),
  row_no            integer       CHECK (row_no > 0),
  item_name         text,
  unit_price        numeric(18,4),
  quantity          numeric(18,4),
  line_total        numeric(18,2),
  amount_in_words   text,          -- 大写金额原文
  confidence        numeric(4,3)  CHECK (confidence BETWEEN 0 AND 1),
  extract_status    text          NOT NULL CHECK (extract_status IN ('ok', 'low_confidence', 'failed')),
  FOREIGN KEY (tenant_id, run_id)     REFERENCES app.review_runs (tenant_id, id),
  FOREIGN KEY (tenant_id, bid_doc_id) REFERENCES app.documents (tenant_id, id)
);

CREATE INDEX quote_items_run_idx ON app.quote_items (tenant_id, run_id);

ALTER TABLE app.quote_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.quote_items FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.quote_items FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

CREATE FUNCTION app.quote_items_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  r app.review_runs%ROWTYPE;
BEGIN
  SELECT * INTO r FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
  IF r.id IS NULL THEN
    RAISE EXCEPTION '找不到这次检查（不存在，或不属于当前租户）：run_id=%', NEW.run_id;
  ELSIF r.status <> 'running' THEN
    RAISE EXCEPTION '检查是 % 状态，只有进行中才能写报价明细', r.status;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM app.documents d
                  WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.bid_doc_id AND d.batch_id = r.bid_batch_id) THEN
    RAISE EXCEPTION '报价明细的来源文件不在这次检查的投标批次里：bid_doc_id=%', NEW.bid_doc_id;
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER quote_items_before_insert
  BEFORE INSERT ON app.quote_items
  FOR EACH ROW EXECUTE FUNCTION app.quote_items_before_insert();

-- ============================================================
-- 5. review_findings：问题清单
-- ============================================================
-- 判误报时指认的证据：非空数组，每项都要有文件、页码、页面指纹
CREATE FUNCTION app.override_refs_valid(refs jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE
AS $$
  -- 没填（NULL）也算不合格：CHECK 遇到 NULL 会放行，所以这里一律返回 true / false
  SELECT COALESCE(
           jsonb_typeof(refs) = 'array' AND jsonb_array_length(refs) > 0
           AND NOT EXISTS (
             SELECT 1 FROM jsonb_array_elements(refs) e
              WHERE jsonb_typeof(e) <> 'object'
                 OR COALESCE(e ->> 'bid_doc_id', '') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                 OR CASE WHEN jsonb_typeof(e -> 'bid_page') = 'number' THEN (e ->> 'bid_page')::numeric < 1 ELSE true END
                 OR COALESCE(e ->> 'page_content_sha256', '') !~ '^[0-9a-f]{64}$'),
           false)
$$;

CREATE TABLE app.review_findings (
  id                          uuid    PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                   uuid    NOT NULL,
  run_id                      uuid    NOT NULL,
  checkpoint_id               uuid,           -- 全局问题（报价核查失败等）为空
  checkpoint_lineage_id       uuid,           -- 冗余要点终身编号，供跨版本检索；由触发器核对
  checkpoint_snapshot_text    text,           -- 结标清理时置空
  finding_type                text    NOT NULL
                                      CHECK (finding_type IN ('compliance_gap', 'quote_math', 'ceiling_exceed', 'fast_fail', 'check_failed')),
  level                       text    NOT NULL CHECK (level IN ('red', 'yellow', 'need_human')),
  diff_reason                 text,           -- 结标清理时置空
  evidence_refs_json          jsonb   NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(evidence_refs_json) = 'array'),
  override_evidence_refs_json jsonb,
  base_fingerprint            text    CHECK (base_fingerprint ~ '^[0-9a-f]{64}$'),
  disposition                 text    NOT NULL DEFAULT 'open'
                                      CHECK (disposition IN ('open', 'human_approved', 'overruled_false_positive', 'need_human_resolved', 'fixed')),
  disposition_reason          text,
  inherited_from_finding_id   uuid,
  version                     integer NOT NULL DEFAULT 1,
  FOREIGN KEY (tenant_id, run_id)                    REFERENCES app.review_runs (tenant_id, id),
  FOREIGN KEY (tenant_id, checkpoint_id)             REFERENCES app.checkpoints (tenant_id, id),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, inherited_from_finding_id) REFERENCES app.review_findings (tenant_id, id),
  -- 决策 1 + 决策 5：超限一定是红灯；金额对不上但都没超限是待人工确认；「系统未完成核查」只有红灯或待人工确认
  CHECK (finding_type <> 'ceiling_exceed' OR level = 'red'),
  CHECK (finding_type <> 'quote_math'     OR level = 'need_human'),
  CHECK (finding_type <> 'check_failed'   OR level IN ('red', 'need_human')),
  -- 除「待处理」和「已改稿」外，处置都要写理由
  CHECK (disposition IN ('open', 'fixed') OR btrim(COALESCE(disposition_reason, '')) <> ''),
  -- 判误报必须指认证据页
  CHECK (disposition <> 'overruled_false_positive' OR app.override_refs_valid(override_evidence_refs_json)),
  -- 处置方式要和问题类别对得上（按原型：红黄灯「人工确认无问题 / 系统判错了」，待人工确认和核查失败「看过了没问题」）
  CHECK (disposition NOT IN ('human_approved', 'overruled_false_positive') OR (level IN ('red', 'yellow') AND finding_type <> 'check_failed')),
  CHECK (disposition <> 'need_human_resolved' OR level = 'need_human' OR finding_type = 'check_failed')
);

CREATE INDEX review_findings_run_idx ON app.review_findings (tenant_id, run_id);
CREATE INDEX review_findings_lineage_idx ON app.review_findings (tenant_id, checkpoint_lineage_id);

ALTER TABLE app.review_findings ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.review_findings FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.review_findings FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 写入问题：检查必须在进行中；挂的要点必须属于这次检查的要点表，终身编号要对得上；
-- 超限问题必须写明理由；继承只能继承同一项目、同一终身编号、已处置过的问题
CREATE FUNCTION app.review_findings_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  r       app.review_runs%ROWTYPE;
  cp_set  uuid;
  cp_lin  uuid;
  src_lin uuid;
  src_dis text;
  src_prj uuid;
BEGIN
  SELECT * INTO r FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
  IF r.id IS NULL THEN
    RAISE EXCEPTION '找不到这次检查（不存在，或不属于当前租户）：run_id=%', NEW.run_id;
  ELSIF r.status <> 'running' THEN
    RAISE EXCEPTION '检查是 % 状态，只有进行中才能写问题', r.status;
  END IF;

  IF NEW.checkpoint_id IS NULL THEN
    IF NEW.checkpoint_lineage_id IS NOT NULL THEN
      RAISE EXCEPTION '全局问题（不挂要点）不能带要点终身编号';
    END IF;
  ELSE
    SELECT checkpoint_set_id, lineage_id INTO cp_set, cp_lin
      FROM app.checkpoints WHERE tenant_id = NEW.tenant_id AND id = NEW.checkpoint_id;
    IF cp_set IS DISTINCT FROM r.checkpoint_set_id THEN
      RAISE EXCEPTION '问题挂的要点不属于这次检查用的要点表版本：checkpoint_id=%', NEW.checkpoint_id;
    END IF;
    IF NEW.checkpoint_lineage_id IS DISTINCT FROM cp_lin THEN
      RAISE EXCEPTION '问题里的要点终身编号和要点本身对不上：checkpoint_id=%', NEW.checkpoint_id;
    END IF;
  END IF;

  IF NEW.finding_type = 'ceiling_exceed' AND btrim(COALESCE(NEW.diff_reason, '')) = '' THEN
    RAISE EXCEPTION '超过最高限价的问题必须在 diff_reason 里列出所有可能的总价、标出哪几项超限';
  END IF;

  IF NEW.disposition <> 'open' AND NEW.inherited_from_finding_id IS NULL THEN
    RAISE EXCEPTION '新问题只能是待处理（open）；只有继承来的问题才能直接带处置结果';
  END IF;

  IF NEW.inherited_from_finding_id IS NOT NULL THEN
    SELECT f.checkpoint_lineage_id, f.disposition, rr.project_id INTO src_lin, src_dis, src_prj
      FROM app.review_findings f JOIN app.review_runs rr ON rr.tenant_id = f.tenant_id AND rr.id = f.run_id
     WHERE f.tenant_id = NEW.tenant_id AND f.id = NEW.inherited_from_finding_id;
    IF src_prj IS DISTINCT FROM r.project_id THEN
      RAISE EXCEPTION '只能继承同一项目里的历史问题（演练项目也不能跨项目继承）';
    ELSIF src_lin IS NULL OR src_lin IS DISTINCT FROM NEW.checkpoint_lineage_id THEN
      RAISE EXCEPTION '只能继承同一条要点（终身编号相同）的历史问题';
    ELSIF src_dis = 'open' THEN
      RAISE EXCEPTION '被继承的历史问题还没处置，不能继承';
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER review_findings_before_insert
  BEFORE INSERT ON app.review_findings
  FOR EACH ROW EXECUTE FUNCTION app.review_findings_before_insert();

-- 修改问题：问题本身（类别、级别、挂的要点、指纹、继承来源）永不可改；
-- 处置只能在检查完成后进行；问题原文快照和理由只能在结标清理时置空
CREATE FUNCTION app.review_findings_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  st text;
BEGIN
  IF (NEW.id, NEW.tenant_id, NEW.run_id, NEW.checkpoint_id, NEW.checkpoint_lineage_id, NEW.finding_type, NEW.level,
      NEW.evidence_refs_json, NEW.base_fingerprint, NEW.inherited_from_finding_id)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.run_id, OLD.checkpoint_id, OLD.checkpoint_lineage_id, OLD.finding_type, OLD.level,
      OLD.evidence_refs_json, OLD.base_fingerprint, OLD.inherited_from_finding_id) THEN
    RAISE EXCEPTION '问题的类别、级别、要点、证据、指纹、继承来源都不能修改：finding_id=%', OLD.id;
  END IF;

  IF (NEW.checkpoint_snapshot_text IS DISTINCT FROM OLD.checkpoint_snapshot_text AND NEW.checkpoint_snapshot_text IS NOT NULL)
     OR (NEW.diff_reason IS DISTINCT FROM OLD.diff_reason AND NEW.diff_reason IS NOT NULL) THEN
    RAISE EXCEPTION '问题的要点快照和判定理由只能在结标清理时置空，不能改写：finding_id=%', OLD.id;
  END IF;

  IF (NEW.disposition, NEW.disposition_reason, NEW.override_evidence_refs_json)
     IS DISTINCT FROM (OLD.disposition, OLD.disposition_reason, OLD.override_evidence_refs_json) THEN
    SELECT status INTO st FROM app.review_runs WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
    IF st IS DISTINCT FROM 'completed' THEN
      RAISE EXCEPTION '检查完成后才能处置问题（当前 %）', st;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER review_findings_before_update
  BEFORE UPDATE ON app.review_findings
  FOR EACH ROW EXECUTE FUNCTION app.review_findings_before_update();

-- ============================================================
-- 6. 表权限
--    Web：发起检查、申请取消、看结果、处置问题
--    Worker：推进检查状态、领任务（只能经领任务函数）、写报价明细和问题；结标清理时删报价明细、置空问题原文
-- ============================================================
GRANT SELECT, INSERT ON app.review_runs TO app_web;
GRANT UPDATE (cancel_requested_at) ON app.review_runs TO app_web;
GRANT SELECT ON app.review_runs TO app_worker;
GRANT UPDATE (status, started_at, finished_at, cost_cny) ON app.review_runs TO app_worker;

GRANT SELECT, INSERT ON app.review_jobs TO app_web, app_worker;
GRANT UPDATE (status, worker_id, lease_expires_at, heartbeat_at, attempt_count, error_message) ON app.review_jobs TO app_worker;

GRANT SELECT ON app.quote_items TO app_web;
GRANT SELECT, INSERT, DELETE ON app.quote_items TO app_worker;

GRANT SELECT ON app.review_findings TO app_web, app_worker;
GRANT UPDATE (disposition, disposition_reason, override_evidence_refs_json, version) ON app.review_findings TO app_web;
GRANT INSERT ON app.review_findings TO app_worker;
GRANT UPDATE (checkpoint_snapshot_text, diff_reason) ON app.review_findings TO app_worker;

-- migrate:down

DROP TABLE app.review_findings;
DROP FUNCTION app.review_findings_before_update();
DROP FUNCTION app.review_findings_before_insert();
DROP FUNCTION app.override_refs_valid(jsonb);
DROP TABLE app.quote_items;
DROP FUNCTION app.quote_items_before_insert();
SET LOCAL ROLE job_dequeuer;                          -- 函数归 job_dequeuer 所有，要以它的身份删
DROP FUNCTION app.dequeue_review_job(text, integer);
RESET ROLE;
DROP TABLE app.review_jobs;
DROP FUNCTION app.review_jobs_before_update();
DROP FUNCTION app.review_jobs_before_insert();
DROP FUNCTION app.assert_review_run_complete(app.review_runs);   -- 参数用了检查表的行类型，要先删函数再删表
DROP TABLE app.review_runs;
DROP FUNCTION app.review_runs_before_update();
DROP FUNCTION app.review_runs_before_insert();
