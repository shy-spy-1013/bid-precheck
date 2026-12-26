-- 第 10 批（方案 A）：建单列权限、拆解任务状态与租约、结标清理后的大纲保护。
-- migrate:up

REVOKE INSERT ON app.review_jobs FROM app_web, app_worker;
GRANT INSERT (tenant_id, run_id, job_type, target_id) ON app.review_jobs TO app_web, app_worker;
REVOKE INSERT ON app.tender_jobs FROM app_web;
GRANT INSERT (tenant_id, project_id, batch_id, job_kind) ON app.tender_jobs TO app_web;

ALTER TABLE app.tender_jobs
  ADD CONSTRAINT tender_jobs_running_check CHECK (
    status <> 'running' OR (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
  ADD CONSTRAINT tender_jobs_attempts_check CHECK (attempt_count <= max_attempts);

CREATE OR REPLACE FUNCTION app.tender_jobs_before_insert() RETURNS trigger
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

  IF NEW.pages_total <> 0 OR NEW.pages_done <> 0
     OR NEW.segments_total <> 0 OR NEW.segments_done <> 0
     OR NEW.cost_cny <> 0 OR NEW.candidate_bid_deadline IS NOT NULL
     OR NEW.error_message IS NOT NULL THEN
    RAISE EXCEPTION '新任务不能预填进度、费用、候选截标时间或错误信息';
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

CREATE OR REPLACE FUNCTION app.tender_jobs_before_update() RETURNS trigger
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

  IF NOT ((OLD.status = 'queued' AND NEW.status IN ('queued', 'running', 'cancelled'))
       OR (OLD.status = 'running' AND NEW.status IN ('running', 'queued', 'completed', 'failed', 'cancelled'))) THEN
    RAISE EXCEPTION '不允许的任务状态迁移：% → %', OLD.status, NEW.status;
  END IF;
  IF OLD.status = 'running' AND NEW.status = 'running'
     AND NEW.worker_id IS DISTINCT FROM OLD.worker_id AND OLD.lease_expires_at >= now() THEN
    RAISE EXCEPTION '租约未过期，不能更换 Worker';
  END IF;
  IF NEW.status = 'cancelled' AND NEW.cancel_requested_at IS NULL THEN
    RAISE EXCEPTION '取消任务必须有取消请求';
  END IF;
  IF OLD.status = 'running' AND NEW.status = 'queued' AND NEW.attempt_count >= NEW.max_attempts THEN
    RAISE EXCEPTION '重试次数已用完，不能重新排队';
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

CREATE FUNCTION app.projects_outline_purge_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF (OLD.purged_at IS NOT NULL OR NEW.purged_at IS NOT NULL) AND NEW.outline_json IS NOT NULL THEN
    RAISE EXCEPTION '项目已完成结标清理，不能写入大纲';
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER projects_outline_purge_guard BEFORE UPDATE ON app.projects
  FOR EACH ROW EXECUTE FUNCTION app.projects_outline_purge_guard();

-- migrate:down

DROP TRIGGER projects_outline_purge_guard ON app.projects;
DROP FUNCTION app.projects_outline_purge_guard();

ALTER TABLE app.tender_jobs
  DROP CONSTRAINT tender_jobs_running_check,
  DROP CONSTRAINT tender_jobs_attempts_check;

-- 原触发器仍绑定同一函数，恢复 010 的函数体。
CREATE OR REPLACE FUNCTION app.tender_jobs_before_insert() RETURNS trigger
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

CREATE OR REPLACE FUNCTION app.tender_jobs_before_update() RETURNS trigger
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

REVOKE INSERT (tenant_id, project_id, batch_id, job_kind) ON app.tender_jobs FROM app_web;
GRANT INSERT ON app.tender_jobs TO app_web;
REVOKE INSERT (tenant_id, run_id, job_type, target_id) ON app.review_jobs FROM app_web, app_worker;
GRANT INSERT ON app.review_jobs TO app_web, app_worker;
