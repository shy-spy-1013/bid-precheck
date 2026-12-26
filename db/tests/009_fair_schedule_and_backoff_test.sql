-- 第 9 批测试：重试退避（available_at）与按租户公平调度（dispatched_at）。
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
   '招标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 1),
  ('a0000000-0000-0000-0000-000000000021', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012',
   '投标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('b', 64), 5),
  ('b0000000-0000-0000-0000-000000000020', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010',
   '乙-招标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('c', 64), 1),
  ('b0000000-0000-0000-0000-000000000021', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000012',
   '乙-投标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('d', 64), 4);
UPDATE app.document_batches SET status = 'sealed'
 WHERE tenant_id IN ('a0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000000');

INSERT INTO app.document_pages (id, tenant_id, document_id, page_no) VALUES
  ('a0000000-0000-0000-0000-000000000081', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 1),
  ('a0000000-0000-0000-0000-000000000082', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 2),
  ('a0000000-0000-0000-0000-000000000083', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 3),
  ('b0000000-0000-0000-0000-000000000081', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000021', 1),
  ('b0000000-0000-0000-0000-000000000082', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000021', 2);

INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010'),
  ('b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010');
INSERT INTO app.checkpoints (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json, status) VALUES
  ('a0000000-0000-0000-0000-000000000040', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   gen_random_uuid(), 'CP-001', '资质', 'yellow', '具备等保三级测评资质', repeat('1', 64), false, '[{"page": 1}]', 'locked'),
  ('b0000000-0000-0000-0000-000000000040', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000030',
   gen_random_uuid(), 'CP-001', '资质', 'red', '乙的红线要点', repeat('2', 64), false, '[{"page": 1}]', 'locked');
UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()
 WHERE id = 'a0000000-0000-0000-0000-000000000030';
UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'b0000000-0000-0000-0000-000000000001', locked_at = now()
 WHERE id = 'b0000000-0000-0000-0000-000000000030';

INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
  ('a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
   'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'formal'),
  ('b0000000-0000-0000-0000-000000000090', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', false,
   'b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000012', 'formal');

-- ---------- 一、权限与建单约束 ----------
SELECT pg_temp.must_fail('新建任务不能预填 dispatched_at',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id, dispatched_at) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page',
      'a0000000-0000-0000-0000-000000000081', now())$q$,
  '只能是待领取');

-- 甲先建 3 条早期任务，乙后建 2 条晚期任务
INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id, created_at) VALUES
  ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000081', now() - interval '10 minutes'),
  ('a0000000-0000-0000-0000-0000000000a2', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000082', now() - interval '9 minutes'),
  ('a0000000-0000-0000-0000-0000000000a3', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000083', now() - interval '8 minutes'),
  ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090', 'parse_page', 'b0000000-0000-0000-0000-000000000081', now() - interval '2 minutes'),
  ('b0000000-0000-0000-0000-0000000000b2', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090', 'parse_page', 'b0000000-0000-0000-0000-000000000082', now() - interval '1 minute');

SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.must_fail('Web 不能修改 available_at',
  $q$UPDATE app.review_jobs SET available_at = now() + interval '10 seconds' WHERE id = 'a0000000-0000-0000-0000-0000000000a1'$q$,
  'permission denied');

SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('Worker 不能直接修改 dispatched_at',
  $q$UPDATE app.review_jobs SET dispatched_at = now() WHERE id = 'a0000000-0000-0000-0000-0000000000a1'$q$,
  'permission denied');

-- ---------- 二、退避门禁（available_at） ----------
SELECT pg_temp.step($q$UPDATE app.review_jobs SET available_at = now() + interval '30 seconds'
   WHERE id IN ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-0000000000a2', 'a0000000-0000-0000-0000-0000000000a3')$q$, 3);
SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET available_at = now() + interval '30 seconds'
   WHERE id IN ('b0000000-0000-0000-0000-0000000000b1', 'b0000000-0000-0000-0000-0000000000b2')$q$, 2);
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('所有任务都在退避期内时，dequeue_review_job 返回 0 行',
  NOT EXISTS (SELECT 1 FROM app.dequeue_review_job('w-backoff', 60)));

RESET ROLE;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET available_at = now() - interval '1 second'
  WHERE id IN ('a0000000-0000-0000-0000-0000000000a1', 'a0000000-0000-0000-0000-0000000000a2',
               'a0000000-0000-0000-0000-0000000000a3', 'b0000000-0000-0000-0000-0000000000b1',
               'b0000000-0000-0000-0000-0000000000b2')$q$, 5);

-- ---------- 三、按租户公平调度（单 Worker 严格轮询） ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');

-- 第 1 次：双方活跃=0、dispatched=NULL，甲最早任务更早 → 甲 a1
SELECT pg_temp.ok('公平轮询 #1：甲 a1',
  (SELECT job_id FROM app.dequeue_review_job('w-rr', 60)) = 'a0000000-0000-0000-0000-0000000000a1');
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000a1'$q$, 1);

-- 第 2 次：双方活跃=0，甲已派发过、乙从未派发（NULL 最先）→ 乙 b1
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('公平轮询 #2：乙 b1（快任务场景不被甲独占）',
  (SELECT job_id FROM app.dequeue_review_job('w-rr', 60)) = 'b0000000-0000-0000-0000-0000000000b1');
SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'b0000000-0000-0000-0000-0000000000b1'$q$, 1);

-- 第 3 次：双方活跃=0，甲上次派发早于乙 → 甲 a2
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('公平轮询 #3：甲 a2',
  (SELECT job_id FROM app.dequeue_review_job('w-rr', 60)) = 'a0000000-0000-0000-0000-0000000000a2');
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000a2'$q$, 1);

-- 第 4 次：双方活跃=0，乙上次派发早于甲 → 乙 b2
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('公平轮询 #4：乙 b2',
  (SELECT job_id FROM app.dequeue_review_job('w-rr', 60)) = 'b0000000-0000-0000-0000-0000000000b2');
SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'b0000000-0000-0000-0000-0000000000b2'$q$, 1);

-- 第 5 次：仅剩甲 a3 → 甲 a3
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('公平轮询 #5：甲 a3',
  (SELECT job_id FROM app.dequeue_review_job('w-rr', 60)) = 'a0000000-0000-0000-0000-0000000000a3');

-- ---------- 四、按租户公平调度（并发活跃数优先） ----------
RESET ROLE;
-- 新增两组未终结的任务，避免修改上面已 succeeded 的任务（终态不可改）
INSERT INTO app.document_pages (id, tenant_id, document_id, page_no) VALUES
  ('a0000000-0000-0000-0000-000000000084', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 4),
  ('a0000000-0000-0000-0000-000000000085', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 5),
  ('b0000000-0000-0000-0000-000000000083', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000021', 3),
  ('b0000000-0000-0000-0000-000000000084', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000021', 4);
INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id, created_at) VALUES
  ('a0000000-0000-0000-0000-0000000000a4', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000084', now() - interval '5 minutes'),
  ('a0000000-0000-0000-0000-0000000000a5', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000085', now() - interval '4 minutes'),
  ('b0000000-0000-0000-0000-0000000000b3', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090', 'parse_page', 'b0000000-0000-0000-0000-000000000083', now() - interval '2 minutes'),
  ('b0000000-0000-0000-0000-0000000000b4', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090', 'parse_page', 'b0000000-0000-0000-0000-000000000084', now() - interval '1 minute');
-- 保持上面留下的 a3 处于活跃 leased（worker_id 仍是 'w-rr'，模拟甲已有 1 个在途）；把 dispatched_at 调早，测活跃数优先于派发时间
UPDATE app.review_jobs SET lease_expires_at = now() + interval '60 seconds',
       dispatched_at = now() - interval '5 minutes'
 WHERE id = 'a0000000-0000-0000-0000-0000000000a3';
-- 注意：此时甲活跃=1（a3），乙活跃=0；即使甲最近派发早于乙，并发活跃数优先仍应先领乙的 b3
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('并发活跃数优先：甲已有 1 个在途时，先派给活跃数为 0 的乙 b3',
  (SELECT job_id FROM app.dequeue_review_job('w-c2', 60)) = 'b0000000-0000-0000-0000-0000000000b3');

-- ---------- 五、耗尽任务不派发与 job_dequeuer 权限边界 ----------
RESET ROLE;
UPDATE app.review_jobs SET status = 'leased', worker_id = 'w-dead', lease_expires_at = now() - interval '1 second',
       attempt_count = max_attempts
 WHERE id IN ('a0000000-0000-0000-0000-0000000000a4', 'a0000000-0000-0000-0000-0000000000a5', 'b0000000-0000-0000-0000-0000000000b4');
UPDATE app.review_jobs SET lease_expires_at = now() + interval '60 seconds'
 WHERE id IN ('a0000000-0000-0000-0000-0000000000a3', 'b0000000-0000-0000-0000-0000000000b3');

SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('仅剩未到期活跃与耗尽任务时，dequeue_review_job 返回 0 行',
  NOT EXISTS (SELECT 1 FROM app.dequeue_review_job('w-none', 60)));

SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('job_dequeuer 权限未扩大（仍不能读检查表）', 'SELECT * FROM app.review_runs', 'permission denied');

ROLLBACK;
