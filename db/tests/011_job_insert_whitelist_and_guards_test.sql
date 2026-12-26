-- 方案 A。沿用 _setup.psql 的租户编号，所有写入在末尾回滚。
BEGIN;
SELECT pg_temp.seed_two_tenants();
CREATE FUNCTION pg_temp.a(n integer) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
  SELECT ('a0000000-0000-0000-0000-' || lpad(n::text, 12, '0'))::uuid
$$;
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);

INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by) VALUES
  (pg_temp.a(10), pg_temp.a(0), pg_temp.a(2), 'tender_init', pg_temp.a(1)),
  (pg_temp.a(12), pg_temp.a(0), pg_temp.a(2), 'bid', pg_temp.a(1));
INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count)
SELECT tenant_id, project_id, id, '测试.pdf',
       format('tenants/%s/projects/%s/%s.pdf', tenant_id, project_id, id), repeat('a',64), 1
  FROM app.document_batches WHERE tenant_id = pg_temp.a(0);
UPDATE app.document_batches SET status = 'sealed' WHERE tenant_id = pg_temp.a(0);
INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id)
VALUES (pg_temp.a(30), pg_temp.a(0), pg_temp.a(2), pg_temp.a(10));
INSERT INTO app.review_runs (id, tenant_id, project_id, is_drill, checkpoint_set_id, bid_batch_id, entry_mode)
VALUES (pg_temp.a(90), pg_temp.a(0), pg_temp.a(2), false, pg_temp.a(30), pg_temp.a(12), 'skip_stage1');

-- 一、每次只加一列，逐列实写，确保没有被其他列的权限错误掩盖。
-- review_jobs 没有费用列。用系统目录枚举所有非白名单列，新增列也必须默认拒绝。
CREATE FUNCTION pg_temp.review_insert_denials() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_temp.must_fail(current_user::text || ' 不得预填 review_jobs.' || attname::text,
    format($q$INSERT INTO app.review_jobs (tenant_id,run_id,job_type,target_id,%I)
      VALUES (pg_temp.a(0),pg_temp.a(90),'prepare_run',pg_temp.a(90),%s)$q$, attname,
      CASE attname WHEN 'available_at' THEN 'now()' WHEN 'created_at' THEN 'now()'
                   WHEN 'status' THEN quote_literal('leased') WHEN 'attempt_count' THEN '1'
                   ELSE 'DEFAULT' END),
    'permission denied for table review_jobs')
  FROM pg_catalog.pg_attribute
  WHERE attrelid = 'app.review_jobs'::regclass AND attnum > 0 AND NOT attisdropped
    AND attname NOT IN ('tenant_id','run_id','job_type','target_id');
END
$$;

SET LOCAL ROLE app_web;
SELECT pg_temp.review_insert_denials();
SET LOCAL ROLE app_worker;
SELECT pg_temp.review_insert_denials();

SET LOCAL ROLE app_web;
INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id)
VALUES (pg_temp.a(0), pg_temp.a(90), 'prepare_run', pg_temp.a(90));
SELECT pg_temp.ok('Web 四列创建准备任务', (SELECT status='pending' AND attempt_count=0
  FROM app.review_jobs WHERE job_type='prepare_run'));

SET LOCAL ROLE app_worker;
INSERT INTO app.review_jobs (tenant_id, run_id, job_type, target_id)
VALUES (pg_temp.a(0), pg_temp.a(90), 'check_quotes', pg_temp.a(12));
SELECT pg_temp.ok('Worker 四列创建报价核查任务', (SELECT status='pending' AND attempt_count=0
  FROM app.review_jobs WHERE job_type='check_quotes'));

SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('Web 不得预填 tender_jobs.' || attname::text,
  format($q$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind,%I)
    VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender',%s)$q$, attname,
    CASE WHEN attname IN ('created_at','available_at','candidate_bid_deadline') THEN 'now()'
         WHEN attname IN ('pages_total','cost_cny') THEN '1'
         WHEN attname='error_message' THEN quote_literal('预填')
         ELSE 'DEFAULT' END),
  'permission denied for table tender_jobs')
FROM pg_catalog.pg_attribute
WHERE attrelid = 'app.tender_jobs'::regclass AND attnum > 0 AND NOT attisdropped
  AND attname NOT IN ('tenant_id','project_id','batch_id','job_kind');

RESET ROLE;
SELECT pg_temp.must_fail('超级用户不得预填 ' || col,
  format($q$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind,%I)
    VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender',%s)$q$, col, expr),
  '新任务不能预填进度')
FROM (VALUES ('pages_total','1'), ('pages_done','1'), ('segments_total','1'), ('segments_done','1'),
             ('cost_cny','0.01'), ('candidate_bid_deadline','now()'), ('error_message',quote_literal('预填')))
  AS cases(col,expr);

SET LOCAL ROLE app_web;
INSERT INTO app.tender_jobs (tenant_id, project_id, batch_id, job_kind)
VALUES (pg_temp.a(0), pg_temp.a(2), pg_temp.a(10), 'extract_tender');
SELECT pg_temp.ok('Web 四列建单，进度和费用为零，候选时间和错误为空',
  (SELECT status='queued' AND pages_total=0 AND pages_done=0 AND segments_total=0 AND segments_done=0
          AND cost_cny=0 AND candidate_bid_deadline IS NULL AND error_message IS NULL FROM app.tender_jobs));

-- 二、约束按名称匹配。跳态测试带足终态字段，不能因为缺产物或缺结束时间而误过。
RESET ROLE;
SELECT pg_temp.must_fail('不能超过最大重试次数',
  'UPDATE app.tender_jobs SET attempt_count=max_attempts+1', 'tender_jobs_attempts_check');
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('运行中不能缺 Worker',
  $$UPDATE app.tender_jobs SET status='running',lease_expires_at=now()$$, 'tender_jobs_running_check');
SELECT pg_temp.must_fail('运行中不能缺租约',
  $$UPDATE app.tender_jobs SET status='running',worker_id='w'$$, 'tender_jobs_running_check');
SELECT pg_temp.must_fail('排队不能跳到完成',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_checkpoint_set_id=pg_temp.a(30)$$,
  '不允许的任务状态迁移');
SELECT pg_temp.must_fail('排队不能跳到失败',
  $$UPDATE app.tender_jobs SET status='failed',finished_at=now()$$, '不允许的任务状态迁移');
SELECT pg_temp.must_fail('未请求不能取消排队任务',
  $$UPDATE app.tender_jobs SET status='cancelled',finished_at=now()$$, '取消任务必须有取消请求');

SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w')$$,1);
SELECT pg_temp.ok('排队后正常领取', (SELECT status='running' AND worker_id='w'
  AND lease_expires_at>now() AND attempt_count=1 FROM app.tender_jobs));
SAVEPOINT running;
SELECT pg_temp.must_fail('租约有效时不能换人',
  $$UPDATE app.tender_jobs SET worker_id='other'$$, '租约未过期');
SELECT pg_temp.step('UPDATE app.tender_jobs SET lease_expires_at=now()',1);
SELECT pg_temp.must_fail('刚好等于事务时间仍不可换人',
  $$UPDATE app.tender_jobs SET worker_id='other'$$, '租约未过期');
SELECT pg_temp.step($$UPDATE app.tender_jobs SET lease_expires_at=now()-interval '1 second'$$,1);
SELECT pg_temp.ok('过期允许重领', (SELECT job_id IS NOT NULL FROM app.dequeue_tender_job('other')));
SELECT pg_temp.ok('重领后已换人并计次', (SELECT worker_id='other' AND attempt_count=2 FROM app.tender_jobs));
ROLLBACK TO running;

SELECT pg_temp.must_fail('未请求不能取消执行中任务',
  $$UPDATE app.tender_jobs SET status='cancelled',finished_at=now()$$, '取消任务必须有取消请求');
SET LOCAL ROLE app_web;
SELECT pg_temp.step('UPDATE app.tender_jobs SET cancel_requested_at=now()',1);
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='cancelled',finished_at=now()$$,1);
SELECT pg_temp.ok('Web 请求后 Worker 可以取消', (SELECT status='cancelled' FROM app.tender_jobs));
ROLLBACK TO running;

RESET ROLE;
UPDATE app.tender_jobs SET attempt_count=max_attempts;
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('重试耗尽不能退回队列',
  $$UPDATE app.tender_jobs SET status='queued',worker_id=NULL,lease_expires_at=NULL$$, '重试次数已用完');
ROLLBACK TO running;
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='queued',worker_id=NULL,lease_expires_at=NULL$$,1);
SELECT pg_temp.ok('仍有次数可退回排队', (SELECT status='queued' AND attempt_count=1 FROM app.tender_jobs));
ROLLBACK TO running;
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='completed',finished_at=now(),
  result_checkpoint_set_id=pg_temp.a(30)$$,1);
SELECT pg_temp.ok('运行后可正常完成', (SELECT status='completed' AND result_checkpoint_set_id=pg_temp.a(30)
  FROM app.tender_jobs));

-- 三、清理时必须同步清空大纲。分别覆盖只有 NEW、只有 OLD 和两者均已清理。
SELECT pg_temp.step($$UPDATE app.projects SET outline_json='{"chapters":[]}' WHERE id=pg_temp.a(2)$$,1);
SELECT pg_temp.ok('未清理项目能保存大纲',
  (SELECT outline_json='{"chapters":[]}'::jsonb FROM app.projects WHERE id=pg_temp.a(2)));
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('清理不能保留大纲',
  'UPDATE app.projects SET purged_at=now() WHERE id=pg_temp.a(2)', '项目已完成结标清理，不能写入大纲');
SELECT pg_temp.step('UPDATE app.projects SET purged_at=now(),outline_json=NULL WHERE id=pg_temp.a(2)',1);
SELECT pg_temp.ok('清理与清空大纲可同时完成',
  (SELECT purged_at=now() AND outline_json IS NULL FROM app.projects WHERE id=pg_temp.a(2)));
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('Worker 不能回填已清理项目',
  $$UPDATE app.projects SET outline_json='{}' WHERE id=pg_temp.a(2)$$, '项目已完成结标清理，不能写入大纲');
RESET ROLE;
SELECT pg_temp.must_fail('超级用户不能回填已清理项目',
  $$UPDATE app.projects SET outline_json='{}' WHERE id=pg_temp.a(2)$$, '项目已完成结标清理，不能写入大纲');
SELECT pg_temp.must_fail('同时清除清理时间也不能回填',
  $$UPDATE app.projects SET purged_at=NULL,outline_json='{}' WHERE id=pg_temp.a(2)$$,
  '项目已完成结标清理，不能写入大纲');

ROLLBACK;
