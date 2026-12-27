-- 第 8 批测试：prepare_run 启动任务 + reap_one_expired_review_job() 回收函数权限与单事务原子收尾。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- ---------- 准备（超级用户） ----------
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', 'a0000000-0000-0000-0000-000000000001'),
  ('b0000000-0000-0000-0000-000000000010', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'tender_init', 'b0000000-0000-0000-0000-000000000001'),
  ('b0000000-0000-0000-0000-000000000012', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'bid', 'b0000000-0000-0000-0000-000000000001');
INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('a0000000-0000-0000-0000-000000000020', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010',
   '招标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 10),
  ('a0000000-0000-0000-0000-000000000021', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012',
   '投标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('b', 64), 1),
  ('b0000000-0000-0000-0000-000000000020', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010',
   '乙-招标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('c', 64), 10),
  ('b0000000-0000-0000-0000-000000000021', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000012',
   '乙-投标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('d', 64), 1);
UPDATE app.document_batches SET status = 'sealed'
 WHERE tenant_id IN ('a0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000000');

INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010'),
  ('b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010');
INSERT INTO app.checkpoints (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json, status) VALUES
  ('a0000000-0000-0000-0000-000000000040', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   gen_random_uuid(), 'CP-001', '资质', 'yellow', '具备等保三级测评资质', repeat('1', 64), false, '[{"page": 1}]', 'locked'),
  ('b0000000-0000-0000-0000-000000000040', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000030',
   gen_random_uuid(), 'CP-001', '资质', 'red', '乙的红线要点', repeat('2', 64), false, '[{"page": 1}]', 'locked');
UPDATE app.checkpoint_sets SET quote_requirement='not_applicable', status = 'locked', locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()
 WHERE id = 'a0000000-0000-0000-0000-000000000030';
UPDATE app.checkpoint_sets SET quote_requirement='not_applicable', status = 'locked', locked_by = 'b0000000-0000-0000-0000-000000000001', locked_at = now()
 WHERE id = 'b0000000-0000-0000-0000-000000000030';

-- ---------- 一、prepare_run 任务约束与完成前校验 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');

SELECT pg_temp.step($q$INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
   ('a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
    'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'formal')$q$, 1);
SELECT pg_temp.must_fail('prepare_run 的 target_id 必须等于 run_id',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'prepare_run', gen_random_uuid())$q$,
  '任务目标不属于这次检查');
-- 011：固定任务编号只用于夹具，后续断言仍在原角色下执行。
RESET ROLE;
SELECT pg_temp.step($q$INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
   ('a0000000-0000-0000-0000-0000000000a0', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090',
    'prepare_run', 'a0000000-0000-0000-0000-000000000090')$q$, 1);
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('同一轮检查不能建两条 prepare_run',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'prepare_run', 'a0000000-0000-0000-0000-000000000090')$q$,
  'duplicate key');
SELECT pg_temp.must_fail('Web 不能调用 reap_one_expired_review_job',
  $q$SELECT * FROM app.reap_one_expired_review_job()$q$,
  'permission denied');

SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_runs SET status = 'running', started_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$, 1);
SELECT pg_temp.step($q$INSERT INTO app.document_pages (id, tenant_id, document_id, page_no, parse_route, parse_status, page_content_sha256) VALUES
   ('a0000000-0000-0000-0000-000000000081', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 1, 'native', 'ok', repeat('9', 64))$q$, 1);
RESET ROLE;
SELECT pg_temp.step($q$INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
   ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000040'),
   ('a0000000-0000-0000-0000-0000000000a2', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_quotes',     'a0000000-0000-0000-0000-000000000012')$q$, 2);
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'leased', worker_id = 'w1', lease_expires_at = now() + interval '1 minute', attempt_count = 1
   WHERE id IN ('a0000000-0000-0000-0000-0000000000a0', 'a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-0000000000a2')$q$, 3);
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-0000000000a2')$q$, 2);

RESET ROLE;
SELECT pg_temp.must_fail('prepare_run 为 failed 时，即使页面和核查任务都成功，也不允许置为 completed',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'failed', error_message = '初始化崩溃' WHERE id = 'a0000000-0000-0000-0000-0000000000a0';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  'prepare_run');

SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000a0'$q$, 1);
SELECT pg_temp.ok('prepare_run 成功且四重校验满足时，可正常完成',
  pg_temp.affected($q$UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$) = 1);

-- ---------- 二、reap_one_expired_review_job() 签名、边界与同事务收尾 ----------
RESET ROLE;
INSERT INTO app.document_pages (id, tenant_id, document_id, page_no, parse_route, parse_status, page_content_sha256) VALUES
  ('b0000000-0000-0000-0000-000000000081', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000021', 1, 'native', 'ok', repeat('8', 64));
INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
  ('b0000000-0000-0000-0000-000000000090', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', false,
   'b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000012', 'formal');
UPDATE app.review_runs SET status = 'running', started_at = now()
 WHERE id = 'b0000000-0000-0000-0000-000000000090';
INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
  ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090',
   'check_quotes', 'b0000000-0000-0000-0000-000000000012'),
  ('b0000000-0000-0000-0000-0000000000b2', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090',
   'prepare_run', 'b0000000-0000-0000-0000-000000000090'),
  ('b0000000-0000-0000-0000-0000000000b3', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090',
   'check_checkpoint', 'b0000000-0000-0000-0000-000000000040');
-- b1: 未到期、已用完次数；b2: 已到期、仍有重试次数；b3: 未到期、已用完次数（稍后拨成过期再验证回收）
UPDATE app.review_jobs SET status = 'leased', attempt_count = 3, worker_id = 'w-alive', lease_expires_at = now() + interval '1 minute'
 WHERE id IN ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-0000000000b3');
UPDATE app.review_jobs SET status = 'leased', attempt_count = 1, worker_id = 'w-retry', lease_expires_at = now() - interval '5 seconds'
 WHERE id = 'b0000000-0000-0000-0000-0000000000b2';

SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('reap_one_expired_review_job 只返回 job_id、tenant_id 两列',
  pg_get_function_result('app.reap_one_expired_review_job()'::regprocedure) = 'TABLE(job_id uuid, tenant_id uuid)');
SELECT pg_temp.ok('未到期的任务（b1/b3）和仍有重试次数的过期任务（b2）都不会被回收',
  NOT EXISTS (SELECT 1 FROM app.reap_one_expired_review_job()));

RESET ROLE;
UPDATE app.review_jobs SET status = 'succeeded', worker_id = NULL, lease_expires_at = NULL
 WHERE id IN ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-0000000000b2');
UPDATE app.review_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = 'b0000000-0000-0000-0000-0000000000b3';
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('不设租户可跨租户回收已过期且重试耗尽的最后一条任务',
  (SELECT job_id = 'b0000000-0000-0000-0000-0000000000b3' AND tenant_id = 'b0000000-0000-0000-0000-000000000000'
     FROM app.reap_one_expired_review_job()));

-- 同一事务内拿到 tenant_id 后先 SET LOCAL，再走普通 RLS 写 check_failed 并完成 run
SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$INSERT INTO app.review_findings
   (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level, diff_reason)
   SELECT tenant_id, 'b0000000-0000-0000-0000-000000000090', id, lineage_id, 'check_failed', 'red', '系统未完成核查，请人工核对'
     FROM app.checkpoints WHERE id = 'b0000000-0000-0000-0000-000000000040'$q$, 1);
SELECT pg_temp.ok('同一事务内设租户补写 check_failed 后，最后一条超时任务也能正常把检查收尾为 completed',
  pg_temp.affected($q$UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'b0000000-0000-0000-0000-000000000090'$q$) = 1);

SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('job_dequeuer 权限未扩大（仍不能读检查表）', 'SELECT * FROM app.review_runs', 'permission denied');

ROLLBACK;
