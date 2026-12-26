-- 第 4 批测试：发起检查与自动冻结、双击防重、领任务函数（决策 2）、完成前四重校验（N1 + P0-a + P0-b + 要求 2）、
--             问题清单约束与人工处置、继承、取消、租户隔离。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
-- 编号：…0010 招标批次 …0012 投标批次 …0014 演练投标批次；…0020–0023 文件；…0030 要点表 …0032 演练要点表；
--       …0040 CP-001（红线）…0041 CP-002（黄灯）…0043 演练要点；…0050/0051 终身编号；…0060 限价；…0081/0082 投标文件第 1/2 页；
--       …0090 检查 R1 …0091 R2 …0092 演练 R3；…00b0–00b3 R1 的任务；…00c0–00c3 问题 F1–F4
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- ---------- 准备（超级用户） ----------
INSERT INTO app.projects (id, tenant_id, name, created_by, is_drill) VALUES
  ('a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000000', '甲-演练项目', 'a0000000-0000-0000-0000-000000000001', true);
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000014', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'bid', 'a0000000-0000-0000-0000-000000000001'),
  ('b0000000-0000-0000-0000-000000000010', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'tender_init', 'b0000000-0000-0000-0000-000000000001'),
  ('b0000000-0000-0000-0000-000000000012', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'bid', 'b0000000-0000-0000-0000-000000000001');
INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('a0000000-0000-0000-0000-000000000020', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010',
   '招标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 120),
  ('a0000000-0000-0000-0000-000000000021', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012',
   '投标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('b', 64), 2),
  ('a0000000-0000-0000-0000-000000000023', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000014',
   '演练投标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000006/bid/1.pdf', repeat('c', 64), 1),
  ('b0000000-0000-0000-0000-000000000020', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010',
   '乙-招标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('d', 64), 50),
  ('b0000000-0000-0000-0000-000000000021', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000012',
   '乙-投标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('e', 64), 1);
-- 只封存本测试造的两家租户的批次：库里可能还有开发数据（scripts/seed_dev.py、本地试用），不能碰
UPDATE app.document_batches SET status = 'sealed'
 WHERE tenant_id IN ('a0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000000');
INSERT INTO app.document_pages (id, tenant_id, document_id, page_no) VALUES
  ('a0000000-0000-0000-0000-000000000081', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 1),
  ('a0000000-0000-0000-0000-000000000082', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 2);
INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010'),
  ('a0000000-0000-0000-0000-000000000032', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', NULL),
  ('b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010');
INSERT INTO app.checkpoints (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json, status) VALUES
  ('a0000000-0000-0000-0000-000000000040', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   'a0000000-0000-0000-0000-000000000050', 'CP-001', '报价', 'red', '投标总价不得超过最高限价 385 万元', repeat('1', 64), false, '[{"page": 8}]', 'pending'),
  ('a0000000-0000-0000-0000-000000000041', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   'a0000000-0000-0000-0000-000000000051', 'CP-002', '资质', 'yellow', '具备等保三级测评资质', repeat('2', 64), false, '[{"page": 21}]', 'pending'),
  ('a0000000-0000-0000-0000-000000000043', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000032',
   gen_random_uuid(), 'CP-001', '报价', 'red', '手填：最高限价 358 万', repeat('3', 64), true, '[]', 'pending'),
  ('b0000000-0000-0000-0000-000000000040', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000030',
   gen_random_uuid(), 'CP-001', '报价', 'red', '乙的要点', repeat('4', 64), false, '[{"page": 1}]', 'locked');
INSERT INTO app.tender_lot_limits (id, tenant_id, checkpoint_set_id, budget_amount, max_ceiling_price, source_doc_id, source_page) VALUES
  ('a0000000-0000-0000-0000-000000000060', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', 3900000, 3850000, 'a0000000-0000-0000-0000-000000000020', 8);
UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'b0000000-0000-0000-0000-000000000001', locked_at = now()
 WHERE id = 'b0000000-0000-0000-0000-000000000030';
INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
  ('b0000000-0000-0000-0000-000000000090', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', false,
   'b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000012', 'formal');
-- 乙的一个任务，排在最前面（一小时前建的），最多重试 2 次
INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id, max_attempts, created_at) VALUES
  ('b0000000-0000-0000-0000-0000000000a0', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090',
   'check_quotes', 'b0000000-0000-0000-0000-000000000012', 2, now() - interval '1 hour');

-- ---------- 一、发起检查（Web） ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');

SELECT pg_temp.must_fail('正式检查要求要点表已人工锁定',
  $q$INSERT INTO app.review_runs (tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
      'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'formal')$q$,
  '正式检查要求要点表已人工锁定');
SELECT pg_temp.must_fail('只能检查已封存的投标文件批次（拿招标文件批次来检查被拒）',
  $q$INSERT INTO app.review_runs (tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
      'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000010', 'skip_stage1')$q$,
  '只能针对已封存的投标文件批次');
SELECT pg_temp.must_fail('演练项目只能做演练检查（演练项目发起「先不锁定直接检查」被拒）',
  $q$INSERT INTO app.review_runs (tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', true,
      'a0000000-0000-0000-0000-000000000032', 'a0000000-0000-0000-0000-000000000014', 'skip_stage1')$q$,
  'check constraint');
SELECT pg_temp.must_fail('正式项目不能冒充演练项目做演练检查（复合外键）',
  $q$INSERT INTO app.review_runs (tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', true,
      'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'drill')$q$,
  'foreign key');

SELECT pg_temp.step($q$INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, checkpoint_set_was_locked_at_submit, bid_batch_id, entry_mode) VALUES
   ('a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
    'a0000000-0000-0000-0000-000000000030', true, 'a0000000-0000-0000-0000-000000000012', 'skip_stage1')$q$, 1);
SELECT pg_temp.ok('「先不锁定直接检查」：要点表在同一事务里自动冻结，并记下「提交时未锁定」（客户端谎报的 true 被纠正）',
  (SELECT status FROM app.checkpoint_sets WHERE id = 'a0000000-0000-0000-0000-000000000030') = 'frozen_unlocked'
  AND (SELECT checkpoint_set_was_locked_at_submit FROM app.review_runs WHERE id = 'a0000000-0000-0000-0000-000000000090') = false);
SELECT pg_temp.must_fail('双击防重：同一份投标文件不能同时有两个进行中的检查',
  $q$INSERT INTO app.review_runs (tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
      'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'skip_stage1')$q$,
  'duplicate key');
SELECT pg_temp.must_fail('Web 不能改「提交时是否已锁定」',
  $q$UPDATE app.review_runs SET checkpoint_set_was_locked_at_submit = true WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  'permission denied');

-- 011：固定任务编号只用于夹具，后续断言仍在原角色下执行。
RESET ROLE;
SELECT pg_temp.step($q$INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
   ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000040'),
   ('a0000000-0000-0000-0000-0000000000b1', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000041'),
   ('a0000000-0000-0000-0000-0000000000b2', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_quotes',     'a0000000-0000-0000-0000-000000000012')$q$, 3);
SET LOCAL ROLE app_web;
SELECT pg_temp.ok('每条有效要点建 1 个核查任务，外加 1 个报价核查任务', (SELECT count(*) FROM app.review_jobs) = 3);
SELECT pg_temp.must_fail('核查任务不能指向别的要点表版本里的要点',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000043')$q$,
  '任务目标不属于这次检查');
SELECT pg_temp.must_fail('报价核查任务的目标必须是这次的投标批次',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_quotes', 'a0000000-0000-0000-0000-000000000010')$q$,
  '任务目标不属于这次检查');
SELECT pg_temp.must_fail('同一条要点不能建两个核查任务',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000040')$q$,
  'duplicate key');
-- 011：越过列权限，继续验证待领取触发器。
RESET ROLE;
SELECT pg_temp.must_fail('新建任务只能是待领取',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id, status, worker_id, lease_expires_at) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000081', 'leased', 'w', now())$q$,
  '只能是待领取');
SET LOCAL ROLE app_web;

-- ---------- 二、领任务函数（决策 2 负向 + 正向） ----------
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('Web 没设租户直接查任务表：0 行', (SELECT count(*) FROM app.review_jobs) = 0);
SELECT pg_temp.must_fail('Web 不能调用领任务函数', $q$SELECT * FROM app.dequeue_review_job('web', 60)$q$, 'permission denied');

SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('Worker 没设租户直接查任务表：0 行', (SELECT count(*) FROM app.review_jobs) = 0);
SELECT pg_temp.ok('领任务函数只返回 job_id、tenant_id 两列',
  pg_get_function_result('app.dequeue_review_job(text, integer)'::regprocedure) = 'TABLE(job_id uuid, tenant_id uuid)');
SELECT pg_temp.ok('Worker 不设租户也能经函数跨租户领任务：先领到最早的乙的任务',
  (SELECT tenant_id FROM app.dequeue_review_job('w1', 60)) = 'b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.must_fail('租约时长不合理被拒', $q$SELECT * FROM app.dequeue_review_job('w1', 999999)$q$, '租约时长');

SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');   -- 领到后，先 SET LOCAL 租户，再走普通隔离
SELECT pg_temp.ok('领到后：状态 leased，记下领取的 Worker、租约到期时间，尝试次数 1',
  (SELECT status = 'leased' AND worker_id = 'w1' AND lease_expires_at > now() AND attempt_count = 1
     FROM app.review_jobs WHERE id = 'b0000000-0000-0000-0000-0000000000a0'));
SELECT pg_temp.must_fail('租约没过期，别的 Worker 不能抢',
  $q$UPDATE app.review_jobs SET worker_id = 'w2' WHERE id = 'b0000000-0000-0000-0000-0000000000a0'$q$,
  '还没过期');
SELECT pg_temp.ok('领取者本人能续租（心跳）',
  pg_temp.affected($q$UPDATE app.review_jobs SET heartbeat_at = now(), lease_expires_at = now() + interval '60 seconds'
     WHERE id = 'b0000000-0000-0000-0000-0000000000a0' AND worker_id = 'w1'$q$) = 1);

RESET ROLE;
UPDATE app.review_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = 'b0000000-0000-0000-0000-0000000000a0';
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('公平调度：乙任务过期后，从未服务过的甲优先于乙被领取',
  (SELECT tenant_id FROM app.dequeue_review_job('w3', 60)) = 'a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.ok('租约过期（Worker 崩溃）的乙任务在甲已有活跃任务后能被别的 Worker 重新领取',
  (SELECT job_id FROM app.dequeue_review_job('w2', 60)) = 'b0000000-0000-0000-0000-0000000000a0');

RESET ROLE;
UPDATE app.review_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = 'b0000000-0000-0000-0000-0000000000a0';
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('租约又过期、且重试次数用完：回收函数显式收回并返回 (job_id, tenant_id)',
  (SELECT job_id = 'b0000000-0000-0000-0000-0000000000a0' AND tenant_id = 'b0000000-0000-0000-0000-000000000000'
     FROM app.reap_one_expired_review_job()));
RESET ROLE;
SELECT pg_temp.ok('（续）乙的任务已判失败，原因写明租约超时',
  (SELECT status = 'failed' AND attempt_count = 2 AND error_message LIKE '租约超时%'
     FROM app.review_jobs WHERE id = 'b0000000-0000-0000-0000-0000000000a0'));
SELECT pg_temp.ok('（续）甲领到的是最早建的 CP-001 核查任务',
  (SELECT status = 'leased' AND worker_id = 'w3' FROM app.review_jobs WHERE id = 'a0000000-0000-0000-0000-0000000000b0'));
SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('job_dequeuer 只能碰任务表（读检查表被拒）', 'SELECT * FROM app.review_runs', 'permission denied');

-- ---------- 三、执行检查（Worker，租户甲） ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.must_fail('检查还没开始，不能写报价明细',
  $q$INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, line_total, extract_status) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'bid_summary', 'grand_total', 'a0000000-0000-0000-0000-000000000021', 1, 3900000, 'ok')$q$,
  '只有进行中');
SELECT pg_temp.step($q$UPDATE app.review_runs SET status = 'running', started_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$, 1);
SELECT pg_temp.must_fail('报价明细的来源文件必须在这次检查的投标批次里',
  $q$INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, line_total, extract_status) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'bid_summary', 'grand_total', 'a0000000-0000-0000-0000-000000000020', 1, 3900000, 'ok')$q$,
  '来源文件不在');
SELECT pg_temp.step($q$INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, row_no, item_name, unit_price, quantity, line_total, amount_in_words, confidence, extract_status) VALUES
   ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'bid_summary', 'grand_total', 'a0000000-0000-0000-0000-000000000021', 1, NULL, '投标总价', NULL, NULL, 3900000, '叁佰捌拾万元整', 0.98, 'ok'),
   ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'price_breakdown', 'detail', 'a0000000-0000-0000-0000-000000000021', 2, 1, '下一代防火墙', 190000, 20, 3800000, NULL, 0.95, 'ok')$q$, 2);
RESET ROLE;
SELECT pg_temp.step($q$INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
   ('a0000000-0000-0000-0000-0000000000b3', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000081')$q$, 1);
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('解析任务只能指向这次投标批次里的页面',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', gen_random_uuid())$q$,
  '任务目标不属于这次检查');

-- 问题清单的约束
SELECT pg_temp.must_fail('超过最高限价只能是红灯',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level, diff_reason) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'ceiling_exceed', 'yellow', 'x')$q$,
  'check constraint');
SELECT pg_temp.must_fail('金额对不上（都没超限）只能是待人工确认',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'quote_math', 'red')$q$,
  'check constraint');
SELECT pg_temp.must_fail('「系统未完成核查」不能是黄灯',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'check_failed', 'yellow')$q$,
  'check constraint');
SELECT pg_temp.must_fail('超限问题必须写明所有可能的总价（diff_reason）',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'ceiling_exceed', 'red')$q$,
  'diff_reason');
SELECT pg_temp.must_fail('问题里的终身编号必须和要点一致',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000040',
      'a0000000-0000-0000-0000-000000000051', 'compliance_gap', 'red')$q$,
  '对不上');
SELECT pg_temp.must_fail('问题不能挂到别的要点表版本里的要点',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000043', 'compliance_gap', 'red')$q$,
  '不属于这次检查');
SELECT pg_temp.must_fail('新问题只能是待处理，不能一写进来就是「已确认无问题」',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level, disposition, disposition_reason) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'compliance_gap', 'yellow', 'human_approved', '自动放行')$q$,
  '只能是待处理');

SELECT pg_temp.step($q$INSERT INTO app.review_findings (id, tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, checkpoint_snapshot_text, finding_type, level, diff_reason, evidence_refs_json) VALUES
   ('a0000000-0000-0000-0000-0000000000c0', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090',
    'a0000000-0000-0000-0000-000000000040', 'a0000000-0000-0000-0000-000000000050', '投标总价不得超过最高限价 385 万元',
    'ceiling_exceed', 'red', '可能的总价：开标一览表小写 390 万（超限）、大写叁佰捌拾万（未超）、单价汇总 380 万（未超）；金额前后不一致，请改稿统一',
    '[{"bid_doc_id": "a0000000-0000-0000-0000-000000000021", "bid_page": 1, "page_content_sha256": "9999999999999999999999999999999999999999999999999999999999999999"}]'),
   ('a0000000-0000-0000-0000-0000000000c1', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090',
    'a0000000-0000-0000-0000-000000000041', 'a0000000-0000-0000-0000-000000000051', NULL, 'compliance_gap', 'yellow', '未找到等保三级测评资质证书', '[]'),
   ('a0000000-0000-0000-0000-0000000000c2', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090',
    NULL, NULL, NULL, 'quote_math', 'need_human', '大写与小写不一致，但都未超限', '[]')$q$, 3);

SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('检查没完成时不能处置问题',
  $q$UPDATE app.review_findings SET disposition = 'human_approved', disposition_reason = '看过了' WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$,
  '检查完成后才能处置');

-- ---------- 四、完成前四重校验（每次只破坏一条，其余都满足；超级用户在子事务里试，失败即回滚） ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('① 全页终态：还有页面在解析中，不能完成',
  $q$UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  '还有页面没解析完');
SELECT pg_temp.step($q$UPDATE app.document_pages SET parse_status = 'ok', parse_route = 'native', page_content_sha256 = repeat('9', 64)
   WHERE id = 'a0000000-0000-0000-0000-000000000081'$q$, 1);
SELECT pg_temp.step($q$UPDATE app.document_pages SET parse_status = 'fast_fail', parse_route = 'vlm', error_message = '扫描页无法识别'
   WHERE id = 'a0000000-0000-0000-0000-000000000082'$q$, 1);

RESET ROLE;
SELECT pg_temp.must_fail('① 全页终态：少了一页的解析记录（2 页只记了 1 页），不能完成',
  $q$DO $d$ BEGIN
     DELETE FROM app.document_pages WHERE id = 'a0000000-0000-0000-0000-000000000082';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '还有页面没解析完');
SELECT pg_temp.must_fail('② P0-b：漏建了 CP-002 的核查任务，不能完成',
  $q$DO $d$ BEGIN
     DELETE FROM app.review_jobs WHERE id = 'a0000000-0000-0000-0000-0000000000b1';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '有效要点 CP-002 没有建核查任务');
SELECT pg_temp.must_fail('② P0-b：没建报价核查任务，不能完成',
  $q$DO $d$ BEGIN
     DELETE FROM app.review_jobs WHERE id = 'a0000000-0000-0000-0000-0000000000b2';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '没有建报价核查任务');
SELECT pg_temp.must_fail('③ 还有任务没结束，不能完成',
  $q$UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  '还有任务没结束');
SELECT pg_temp.must_fail('③ P0-a：其余任务都结束了，只有 1 个任务被取消，也不能算「完成」',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000b0';
     UPDATE app.review_jobs SET status = 'leased', worker_id = 'w1', lease_expires_at = now() + interval '1 minute', attempt_count = 1
      WHERE id IN ('a0000000-0000-0000-0000-0000000000b1', 'a0000000-0000-0000-0000-0000000000b2');
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000b1', 'a0000000-0000-0000-0000-0000000000b2');
     UPDATE app.review_runs SET cancel_requested_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
     UPDATE app.review_jobs SET status = 'cancelled' WHERE id = 'a0000000-0000-0000-0000-0000000000b3';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  'parse_page / cancelled');

-- 真正推进：解析任务成功；CP-002 核查失败（模型超时）；CP-001 和报价核查暂时保持「已领取」
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'leased', worker_id = 'w1', lease_expires_at = now() + interval '1 minute', attempt_count = 1
   WHERE id IN ('a0000000-0000-0000-0000-0000000000b1', 'a0000000-0000-0000-0000-0000000000b2', 'a0000000-0000-0000-0000-0000000000b3')$q$, 3);
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000b3'$q$, 1);
SELECT pg_temp.must_fail('任务标成失败必须写明原因',
  $q$UPDATE app.review_jobs SET status = 'failed' WHERE id = 'a0000000-0000-0000-0000-0000000000b1'$q$,
  'check constraint');
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'failed', error_message = '模型调用超时，重试 3 次仍失败'
   WHERE id = 'a0000000-0000-0000-0000-0000000000b1'$q$, 1);

RESET ROLE;
SELECT pg_temp.must_fail('④a N1：黄灯要点 CP-002 核查失败，却没生成「系统未完成核查」问题，不能完成',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-0000000000b2');
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '要点 CP-002 核查失败');
SELECT pg_temp.must_fail('失败兜底：黄灯要点失败要标「待人工确认」，标成红灯也不算数',
  $q$DO $d$ BEGIN
     INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level) VALUES
       ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000041',
        'a0000000-0000-0000-0000-000000000051', 'check_failed', 'red');
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-0000000000b2');
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '要点 CP-002 核查失败');
SELECT pg_temp.step($q$INSERT INTO app.review_findings (id, tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level, diff_reason) VALUES
   ('a0000000-0000-0000-0000-0000000000c3', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090',
    'a0000000-0000-0000-0000-000000000041', 'a0000000-0000-0000-0000-000000000051', 'check_failed', 'need_human', '系统未完成核查，请人工核对')$q$, 1);
SELECT pg_temp.must_fail('失败兜底：红线要点 CP-001 核查失败，只生成了「待人工确认」级别，不能完成（必须红灯）',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'failed', error_message = '模型调用超时' WHERE id = 'a0000000-0000-0000-0000-0000000000b0';
     INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level) VALUES
       ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'a0000000-0000-0000-0000-000000000040',
        'a0000000-0000-0000-0000-000000000050', 'check_failed', 'need_human');
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000b2';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '要点 CP-001 核查失败');
SELECT pg_temp.must_fail('失败兜底：报价核查任务整体失败，却没生成红灯「系统未完成核查」，不能完成',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id = 'a0000000-0000-0000-0000-0000000000b0';
     UPDATE app.review_jobs SET status = 'failed', error_message = '报价表解析崩溃' WHERE id = 'a0000000-0000-0000-0000-0000000000b2';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '报价核查失败或开标一览表总价没提取成功');
SELECT pg_temp.must_fail('④b 要求 2：报价核查任务成功了，但有一条开标一览表总价提取失败，没生成红灯问题，不能完成',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-0000000000b2');
     INSERT INTO app.quote_items (tenant_id, run_id, source_table_type, row_type, bid_doc_id, page_no, extract_status) VALUES
       ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'bid_summary', 'grand_total', 'a0000000-0000-0000-0000-000000000021', 1, 'failed');
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '报价核查失败或开标一览表总价没提取成功');
SELECT pg_temp.must_fail('④b 要求 2：有最高限价的分包一个合格总价都没提到（只提到明细行），不能完成',
  $q$DO $d$ BEGIN
     UPDATE app.review_jobs SET status = 'succeeded' WHERE id IN ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-0000000000b2');
     DELETE FROM app.quote_items WHERE run_id = 'a0000000-0000-0000-0000-000000000090' AND row_type = 'grand_total';
     UPDATE app.review_runs SET status = 'completed', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090';
   END $d$$q$,
  '报价核查失败或开标一览表总价没提取成功');

-- 四条都满足，Worker 正常完成
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'succeeded'
   WHERE id IN ('a0000000-0000-0000-0000-0000000000b0', 'a0000000-0000-0000-0000-0000000000b2')$q$, 2);
SELECT pg_temp.ok('四条都满足时，Worker 能把检查标为完成',
  pg_temp.affected($q$UPDATE app.review_runs SET status = 'completed', finished_at = now(), cost_cny = 1.2345
     WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$) = 1);
SELECT pg_temp.must_fail('完成后不能再写问题',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, finding_type, level) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'compliance_gap', 'yellow')$q$,
  '只有进行中');
SELECT pg_temp.must_fail('完成后状态不能再改',
  $q$UPDATE app.review_runs SET status = 'failed' WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  '已经是 completed');
SELECT pg_temp.must_fail('完成后不能再加任务',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000090', 'parse_page', 'a0000000-0000-0000-0000-000000000082')$q$,
  '不能再加任务');

-- ---------- 五、人工处置（Web） ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('完成后不能再申请取消',
  $q$UPDATE app.review_runs SET cancel_requested_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  '已经是 completed');
SELECT pg_temp.must_fail('判误报必须指认证据页',
  $q$UPDATE app.review_findings SET disposition = 'overruled_false_positive', disposition_reason = '第 46 页有证书'
     WHERE id = 'a0000000-0000-0000-0000-0000000000c1'$q$,
  'check constraint');
SELECT pg_temp.must_fail('判误报指认的证据要有文件、页码、页面指纹（只写页码被拒）',
  $q$UPDATE app.review_findings SET disposition = 'overruled_false_positive', disposition_reason = '第 46 页有证书',
     override_evidence_refs_json = '[{"bid_page": 46}]' WHERE id = 'a0000000-0000-0000-0000-0000000000c1'$q$,
  'check constraint');
SELECT pg_temp.must_fail('处置为「人工确认无问题」必须写理由',
  $q$UPDATE app.review_findings SET disposition = 'human_approved' WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$,
  'check constraint');
SELECT pg_temp.ok('判误报：写明理由并指认证据页（文件 + 页码 + 页面指纹）',
  pg_temp.affected($q$UPDATE app.review_findings SET disposition = 'overruled_false_positive', disposition_reason = '第 46 页有等保三级测评证书',
     override_evidence_refs_json = '[{"bid_doc_id": "a0000000-0000-0000-0000-000000000021", "bid_page": 46, "page_content_sha256": "8888888888888888888888888888888888888888888888888888888888888888"}]',
     version = version + 1
     WHERE id = 'a0000000-0000-0000-0000-0000000000c1'$q$) = 1);
SELECT pg_temp.must_fail('「待人工确认」的问题不能判误报',
  $q$UPDATE app.review_findings SET disposition = 'overruled_false_positive', disposition_reason = 'x',
     override_evidence_refs_json = '[{"bid_doc_id": "a0000000-0000-0000-0000-000000000021", "bid_page": 1, "page_content_sha256": "8888888888888888888888888888888888888888888888888888888888888888"}]'
     WHERE id = 'a0000000-0000-0000-0000-0000000000c2'$q$,
  'check constraint');
SELECT pg_temp.must_fail('「系统未完成核查」不能判误报（系统根本没查，谈不上判错）',
  $q$UPDATE app.review_findings SET disposition = 'overruled_false_positive', disposition_reason = 'x',
     override_evidence_refs_json = '[{"bid_doc_id": "a0000000-0000-0000-0000-000000000021", "bid_page": 1, "page_content_sha256": "8888888888888888888888888888888888888888888888888888888888888888"}]'
     WHERE id = 'a0000000-0000-0000-0000-0000000000c3'$q$,
  'check constraint');
SELECT pg_temp.ok('「系统未完成核查」可以处置为「已线下核对，没问题」',
  pg_temp.affected($q$UPDATE app.review_findings SET disposition = 'need_human_resolved', disposition_reason = '已线下核对资质证书'
     WHERE id = 'a0000000-0000-0000-0000-0000000000c3'$q$) = 1);
SELECT pg_temp.must_fail('Web 不能改问题的级别', $q$UPDATE app.review_findings SET level = 'yellow' WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$,
  'permission denied');

SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('Worker 不能处置问题',
  $q$UPDATE app.review_findings SET disposition = 'fixed' WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$,
  'permission denied');
SELECT pg_temp.ok('结标清理：Worker 能把问题的要点快照和判定理由置空',
  pg_temp.affected($q$UPDATE app.review_findings SET checkpoint_snapshot_text = NULL, diff_reason = NULL
     WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$) = 1);
SELECT pg_temp.must_fail('判定理由只能置空，不能改写',
  $q$UPDATE app.review_findings SET diff_reason = '改写过的理由' WHERE id = 'a0000000-0000-0000-0000-0000000000c2'$q$,
  '只能在结标清理时置空');
SELECT pg_temp.ok('结标清理：Worker 能删报价明细',
  pg_temp.affected($q$DELETE FROM app.quote_items WHERE run_id = 'a0000000-0000-0000-0000-000000000090'$q$) = 2);

-- ---------- 六、第二轮检查与继承 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.step($q$INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
   ('a0000000-0000-0000-0000-000000000091', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', false,
    'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000012', 'skip_stage1')$q$, 1);
SELECT pg_temp.ok('上一轮完成后，同一份投标文件可以再发起一轮（冻结的要点表照样能用）',
  (SELECT status FROM app.review_runs WHERE id = 'a0000000-0000-0000-0000-000000000091') = 'queued');
SELECT pg_temp.step($q$INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode) VALUES
   ('a0000000-0000-0000-0000-000000000092', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', true,
    'a0000000-0000-0000-0000-000000000032', 'a0000000-0000-0000-0000-000000000014', 'drill')$q$, 1);
SELECT pg_temp.ok('演练项目可以发起演练检查', (SELECT is_drill FROM app.review_runs WHERE id = 'a0000000-0000-0000-0000-000000000092'));

SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_runs SET status = 'running', started_at = now()
   WHERE id IN ('a0000000-0000-0000-0000-000000000091', 'a0000000-0000-0000-0000-000000000092')$q$, 2);
SELECT pg_temp.ok('同一项目、同一终身编号、已处置的历史问题可以继承（连同处置结果）',
  pg_temp.affected($q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level,
       disposition, disposition_reason, override_evidence_refs_json, inherited_from_finding_id)
     SELECT tenant_id, 'a0000000-0000-0000-0000-000000000091', checkpoint_id, checkpoint_lineage_id, finding_type, level,
            disposition, disposition_reason, override_evidence_refs_json, id
       FROM app.review_findings WHERE id = 'a0000000-0000-0000-0000-0000000000c1'$q$) = 1);
SELECT pg_temp.must_fail('不能把别的要点的历史问题继承过来（终身编号不同）',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level, inherited_from_finding_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000091', 'a0000000-0000-0000-0000-000000000040',
      'a0000000-0000-0000-0000-000000000050', 'compliance_gap', 'yellow', 'a0000000-0000-0000-0000-0000000000c1')$q$,
  '同一条要点');
SELECT pg_temp.must_fail('还没处置的历史问题不能继承',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level, diff_reason, inherited_from_finding_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000091', 'a0000000-0000-0000-0000-000000000040',
      'a0000000-0000-0000-0000-000000000050', 'ceiling_exceed', 'red', 'x', 'a0000000-0000-0000-0000-0000000000c0')$q$,
  '还没处置');
SELECT pg_temp.must_fail('演练项目不能继承别的项目的问题',
  $q$INSERT INTO app.review_findings (tenant_id, run_id, checkpoint_id, checkpoint_lineage_id, finding_type, level, inherited_from_finding_id)
     SELECT 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000092', c.id, c.lineage_id, 'compliance_gap', 'yellow',
            'a0000000-0000-0000-0000-0000000000c1'
       FROM app.checkpoints c WHERE c.id = 'a0000000-0000-0000-0000-000000000043'$q$,
  '同一项目');

-- ---------- 七、取消 ----------
RESET ROLE;
SELECT pg_temp.step($q$INSERT INTO app.review_jobs (id, tenant_id, run_id, job_type, target_id) VALUES
   ('a0000000-0000-0000-0000-0000000000d0', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000091', 'check_checkpoint', 'a0000000-0000-0000-0000-000000000040')$q$, 1);
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('没申请取消的检查，任务不能标成已取消',
  $q$UPDATE app.review_jobs SET status = 'cancelled' WHERE id = 'a0000000-0000-0000-0000-0000000000d0'$q$,
  '没有申请取消');
SELECT pg_temp.must_fail('没申请取消的检查，不能直接标成已取消',
  $q$UPDATE app.review_runs SET status = 'cancelled', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000091'$q$,
  'check constraint');
SET LOCAL ROLE app_web;
SELECT pg_temp.step($q$UPDATE app.review_runs SET cancel_requested_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000091'$q$, 1);
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($q$UPDATE app.review_jobs SET status = 'cancelled' WHERE id = 'a0000000-0000-0000-0000-0000000000d0'$q$, 1);
SELECT pg_temp.ok('申请取消后，Worker 把任务和检查都标成已取消',
  pg_temp.affected($q$UPDATE app.review_runs SET status = 'cancelled', finished_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000091'$q$) = 1);
SELECT pg_temp.must_fail('已取消的检查不能再改成完成',
  $q$UPDATE app.review_runs SET status = 'completed' WHERE id = 'a0000000-0000-0000-0000-000000000091'$q$,
  '已经是 cancelled');

-- ---------- 八、租户隔离 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.ok('甲看不到乙的检查、任务、问题',
  NOT EXISTS (SELECT 1 FROM app.review_runs WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000')
  AND NOT EXISTS (SELECT 1 FROM app.review_jobs WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000')
  AND NOT EXISTS (SELECT 1 FROM app.review_findings WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000'));
SELECT pg_temp.must_fail('甲不能往乙的检查里加任务',
  $q$INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000090', 'check_quotes', 'b0000000-0000-0000-0000-000000000012')$q$,
  '找不到这次检查');

-- ---------- 九、超级用户也绕不过的规则 ----------
RESET ROLE;
SELECT pg_temp.must_fail('连超级用户也不能改「提交时是否已锁定」',
  $q$UPDATE app.review_runs SET checkpoint_set_was_locked_at_submit = true WHERE id = 'a0000000-0000-0000-0000-000000000090'$q$,
  '都不能修改');
SELECT pg_temp.must_fail('连超级用户也不能改问题的级别',
  $q$UPDATE app.review_findings SET level = 'yellow' WHERE id = 'a0000000-0000-0000-0000-0000000000c0'$q$,
  '都不能修改');
SELECT pg_temp.must_fail('连超级用户也不能改已结束的任务',
  $q$UPDATE app.review_jobs SET status = 'pending' WHERE id = 'a0000000-0000-0000-0000-0000000000b1'$q$,
  '不能再修改');

ROLLBACK;
