-- M5-A 包 1。沿用 _setup.psql 的租户编号，用保存点隔离各次调度的历史。
BEGIN;
SELECT pg_temp.seed_two_tenants();

CREATE FUNCTION pg_temp.a(n integer) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
  SELECT ('a0000000-0000-0000-0000-' || lpad(n::text, 12, '0'))::uuid
$$;
CREATE FUNCTION pg_temp.b(n integer) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
  SELECT ('b0000000-0000-0000-0000-' || lpad(n::text, 12, '0'))::uuid
$$;

-- 甲另有普通项目 3、演练项目 4、已清理项目 5。各自有真实封存记录。
INSERT INTO app.projects (id, tenant_id, created_by, name, is_drill)
SELECT pg_temp.a(n), pg_temp.a(0), pg_temp.a(1), '甲项目' || n, n = 4
  FROM generate_series(3,5) AS n;

INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by,
                                  addendum_seq, official_issued_date)
SELECT pg_temp.a(n), pg_temp.a(0), pg_temp.a(project), kind, pg_temp.a(1),
       seq, CASE WHEN seq IS NOT NULL THEN current_date END
  FROM (VALUES (10,2,'tender_init',NULL), (11,2,'tender_init',NULL), (12,2,'tender_init',NULL),
               (13,2,'tender_init',NULL), (14,4,'tender_init',NULL), (15,5,'tender_init',NULL),
               (16,2,'bid',NULL), (17,3,'tender_init',NULL), (20,2,'addendum',1),
               (21,2,'addendum',2), (22,3,'addendum',1)) AS batches(n,project,kind,seq);
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by)
SELECT pg_temp.b(n), pg_temp.b(0), pg_temp.b(2), 'tender_init', pg_temp.b(1)
  FROM generate_series(10,11) AS n;

INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count)
SELECT tenant_id, project_id, id, '测试.pdf',
       format('tenants/%s/projects/%s/%s.pdf', tenant_id, project_id, id), repeat('a',64), 1
  FROM app.document_batches WHERE id <> pg_temp.a(13);
UPDATE app.document_batches SET status = 'sealed' WHERE id <> pg_temp.a(13);
UPDATE app.projects SET purged_at = now() WHERE id = pg_temp.a(5);

INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  (pg_temp.a(30), pg_temp.a(0), pg_temp.a(2), pg_temp.a(10)),
  (pg_temp.a(31), pg_temp.a(0), pg_temp.a(3), pg_temp.a(17)),
  (pg_temp.b(30), pg_temp.b(0), pg_temp.b(2), pg_temp.b(10));
INSERT INTO app.addendum_proposals (id, tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id) VALUES
  (pg_temp.a(40), pg_temp.a(0), pg_temp.a(2), pg_temp.a(30), pg_temp.a(20)),
  (pg_temp.a(41), pg_temp.a(0), pg_temp.a(2), pg_temp.a(30), pg_temp.a(21)),
  (pg_temp.a(42), pg_temp.a(0), pg_temp.a(3), pg_temp.a(31), pg_temp.a(22));

-- 一、角色与受控函数
SELECT pg_temp.ok('出队和回收归专用角色，固定搜索路径，仅 Worker 可调用',
  (SELECT count(*) = 2 AND bool_and(p.proowner = 'job_dequeuer'::regrole AND p.prosecdef
       AND 'search_path=pg_catalog, app, pg_temp' = ANY(p.proconfig)
       AND has_function_privilege('app_worker', p.oid, 'EXECUTE')
       AND NOT has_function_privilege('app_web', p.oid, 'EXECUTE'))
     FROM pg_proc p WHERE p.oid IN ('app.dequeue_tender_job(text,integer)'::regprocedure,
                                    'app.reap_one_expired_tender_job()'::regprocedure)));
SELECT pg_temp.ok('三角色均无删除权限，出队角色无建表权限',
  NOT has_schema_privilege('job_dequeuer', 'app', 'CREATE')
  AND NOT EXISTS (SELECT FROM unnest(ARRAY['app_web','app_worker','job_dequeuer']) AS r
                   WHERE has_table_privilege(r::name, 'app.tender_jobs', 'DELETE')));

SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('不能读项目', 'SELECT * FROM app.projects', 'permission denied');
SELECT pg_temp.must_fail('不能读文件', 'SELECT * FROM app.documents', 'permission denied');
SELECT pg_temp.must_fail('不能读要点', 'SELECT * FROM app.checkpoints', 'permission denied');
SELECT pg_temp.must_fail('不能读提案', 'SELECT * FROM app.addendum_proposals', 'permission denied');
SELECT pg_temp.must_fail('不能改退避时间', 'UPDATE app.tender_jobs SET available_at=now()', 'permission denied');

SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
SELECT pg_temp.step($q$UPDATE app.projects SET outline_json='{"chapters":[]}' WHERE id=pg_temp.a(2)$q$, 1);
SELECT pg_temp.ok('Worker 能保存大纲', (SELECT outline_json='{"chapters":[]}'::jsonb
  FROM app.projects WHERE id=pg_temp.a(2)));
SELECT pg_temp.must_fail('不能改截标时间', 'UPDATE app.projects SET bid_deadline=now()', 'permission denied');
SELECT pg_temp.must_fail('不能改项目名', $$UPDATE app.projects SET name='新名'$$, 'permission denied');
SELECT pg_temp.must_fail('不能改演练标志', 'UPDATE app.projects SET is_drill=true', 'permission denied');
SELECT pg_temp.must_fail('不能改清理时间', 'UPDATE app.projects SET purged_at=now()', 'permission denied');
SELECT pg_temp.must_fail('Worker 不建单', 'INSERT INTO app.tender_jobs DEFAULT VALUES', 'permission denied');
SELECT pg_temp.must_fail('Worker 不改领取次数', 'UPDATE app.tender_jobs SET attempt_count=1', 'permission denied');
SELECT pg_temp.must_fail('Worker 不改调度历史', 'UPDATE app.tender_jobs SET dispatched_at=now()', 'permission denied');
SELECT pg_temp.must_fail('缺 Worker', 'SELECT * FROM app.dequeue_tender_job(NULL)', 'Worker 编号');
SELECT pg_temp.must_fail('空白 Worker', $$SELECT * FROM app.dequeue_tender_job('   ')$$, 'Worker 编号');
SELECT pg_temp.must_fail('缺租期', $$SELECT * FROM app.dequeue_tender_job('w',NULL)$$, '租约时长');
SELECT pg_temp.must_fail('租期太短', $$SELECT * FROM app.dequeue_tender_job('w',9)$$, '租约时长');
SELECT pg_temp.must_fail('租期太长', $$SELECT * FROM app.dequeue_tender_job('w',3601)$$, '租约时长');

-- 二、Web 建单和来源校验
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('Web 不能出队', $$SELECT * FROM app.dequeue_tender_job('w')$$, 'permission denied');
SELECT pg_temp.must_fail('Web 不能回收', 'SELECT * FROM app.reap_one_expired_tender_job()', 'permission denied');
-- 011：用超级用户继续直接验证原触发器的拒绝原因。
RESET ROLE;
SELECT pg_temp.must_fail('禁止预填 ' || col,
  format($q$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind,%I)
    VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender',%s)$q$, col, expr),
  '新任务必须排队')
FROM (VALUES ('status',quote_literal('running')), ('attempt_count','1'), ('worker_id',quote_literal('w')),
             ('lease_expires_at','now()'), ('heartbeat_at','now()'), ('dispatched_at','now()'),
             ('started_at','now()'), ('finished_at','now()'), ('cancel_requested_at','now()'),
             ('result_checkpoint_set_id','pg_temp.a(30)'), ('result_proposal_id','pg_temp.a(40)')) AS cases(col,expr);
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail(label,
  format($q$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
    VALUES (pg_temp.a(0),pg_temp.a(%s),pg_temp.a(%s),%L)$q$, project,batch,kind), reason)
FROM (VALUES ('演练',4,14,'extract_tender','正式项目'), ('已清理',5,15,'extract_tender','正式项目'),
             ('未封存',2,13,'extract_tender','已封存'), ('跨项目批次',2,17,'extract_tender','本项目'),
             ('初版拒变更',2,20,'extract_tender','类型匹配'), ('初版拒投标',2,16,'extract_tender','类型匹配'),
             ('变更拒初版',2,10,'parse_addendum','类型匹配'), ('变更拒投标',2,16,'parse_addendum','类型匹配'))
  AS cases(label,project,batch,kind,reason);

-- 保存点回滚后也以超级用户构造固定编号、创建时间或重试上限的夹具。
RESET ROLE;
SAVEPOINT lifecycle;
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind,created_at)
VALUES (pg_temp.a(50),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender','2000-01-01');
SET LOCAL ROLE app_web;
SELECT pg_temp.ok('不能倒填入队时间', (SELECT created_at >= now() FROM app.tender_jobs));
SELECT pg_temp.must_fail('排队中不能重复建单',
  $$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
    VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender')$$, 'tender_jobs_one_active_per_batch');
SELECT pg_temp.must_fail('Web 不得改为 ' || s,
  format('UPDATE app.tender_jobs SET status=%L, cancel_requested_at=now()',s), 'Web 只能')
  FROM unnest(ARRAY['running','completed','failed']) AS s;
SELECT pg_temp.must_fail('Web 不得修改 ' || col,
  format('UPDATE app.tender_jobs SET %I=DEFAULT',col), 'permission denied')
  FROM unnest(ARRAY['pages_done','segments_done','worker_id','lease_expires_at','available_at','cost_cny',
                    'candidate_bid_deadline','result_checkpoint_set_id','result_proposal_id']) AS col;
SELECT pg_temp.must_fail('直接取消必须记录请求时间',
  $$UPDATE app.tender_jobs SET status='cancelled',finished_at=now()$$, 'Web 只能');
SELECT pg_temp.must_fail('直接取消必须记录结束时间',
  $$UPDATE app.tender_jobs SET status='cancelled',cancel_requested_at=now()$$, 'tender_jobs_finish_check');
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='cancelled',finished_at=now(),cancel_requested_at=now()$$,1);
SELECT pg_temp.ok('排队时可直接取消', (SELECT status='cancelled' AND finished_at IS NOT NULL
  AND cancel_requested_at IS NOT NULL FROM app.tender_jobs));
SELECT pg_temp.must_fail('取消后不可变', 'UPDATE app.tender_jobs SET cancel_requested_at=now()', '已结束');
RESET ROLE;
SELECT pg_temp.step($$INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind)
  VALUES (pg_temp.a(51),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender')$$,1);

SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('取消后可重建并领取', (SELECT job_id=pg_temp.a(51) AND tenant_id=pg_temp.a(0)
  FROM app.dequeue_tender_job('w')));
SELECT pg_temp.ok('首次领取写入租约与调度记录', (SELECT status='running' AND worker_id='w'
  AND heartbeat_at=now() AND started_at=now() AND lease_expires_at=now()+interval '300 seconds'
  AND dispatched_at IS NOT NULL AND attempt_count=1 FROM app.tender_jobs WHERE id=pg_temp.a(51)));
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('执行中不能重复建单',
  $$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
    VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender')$$, 'tender_jobs_one_active_per_batch');
SELECT pg_temp.must_fail('执行中不能直接取消',
  $$UPDATE app.tender_jobs SET status='cancelled',finished_at=now(),cancel_requested_at=now()
    WHERE id=pg_temp.a(51)$$, 'Web 只能');
SELECT pg_temp.step('UPDATE app.tender_jobs SET cancel_requested_at=now() WHERE id=pg_temp.a(51)',1);
SELECT pg_temp.ok('执行中仅记录取消请求', (SELECT status='running' AND cancel_requested_at IS NOT NULL
  AND finished_at IS NULL FROM app.tender_jobs WHERE id=pg_temp.a(51)));
SELECT pg_temp.must_fail('不可撤销取消请求',
  'UPDATE app.tender_jobs SET cancel_requested_at=NULL WHERE id=pg_temp.a(51)', 'Web 只能');
RESET ROLE;
SELECT pg_temp.must_fail('不可改创建时间',
  $$UPDATE app.tender_jobs SET created_at='2000-01-01' WHERE id=pg_temp.a(51)$$, '不能修改任务');
ROLLBACK TO lifecycle;

-- 三、项目与批次归属。用存在的外租户要点表验证复合外键，避免把触发器拒绝当成外键通过。
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind) VALUES
  (pg_temp.a(50),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender'),
  (pg_temp.a(51),pg_temp.a(0),pg_temp.a(2),pg_temp.a(20),'parse_addendum');
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w')$$,1);
SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w')$$,1);
SELECT pg_temp.must_fail('进度不能超过总量 ' || col,
  format('UPDATE app.tender_jobs SET %I=1',col), 'check constraint')
  FROM unnest(ARRAY['pages_done','segments_done']) AS col;
SELECT pg_temp.must_fail('终态必须记录结束时间',
  $$UPDATE app.tender_jobs SET status='failed'$$, 'tender_jobs_finish_check');
SELECT pg_temp.must_fail('执行中不得记录结束时间',
  'UPDATE app.tender_jobs SET finished_at=now()', 'tender_jobs_finish_check');
SELECT pg_temp.must_fail('回到队列要释放租约',
  $$UPDATE app.tender_jobs SET status='queued'$$, 'tender_jobs_queued_check');
SELECT pg_temp.must_fail('未完成不能写产物',
  'UPDATE app.tender_jobs SET result_checkpoint_set_id=pg_temp.a(30) WHERE id=pg_temp.a(50)', 'tender_jobs_result_check');
SELECT pg_temp.must_fail('缺少或错配产物 ' || label,
  format($q$UPDATE app.tender_jobs SET status='completed',finished_at=now(),%s WHERE id=pg_temp.a(%s)$q$,
         assignment,n), 'tender_jobs_result_check')
  FROM (VALUES ('初版缺要点',50,'result_checkpoint_set_id=NULL'),
               ('变更缺提案',51,'result_proposal_id=NULL'),
               ('变更误填要点',51,'result_checkpoint_set_id=pg_temp.a(30)'),
               ('变更双产物',51,'result_checkpoint_set_id=pg_temp.a(30),result_proposal_id=pg_temp.a(40)'))
       AS cases(label,n,assignment);
SELECT pg_temp.must_fail('初版误填提案',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_proposal_id=pg_temp.a(40)
    WHERE id=pg_temp.a(50)$$, '提案不属于');
SELECT pg_temp.must_fail('跨租户要点表',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_checkpoint_set_id=pg_temp.b(30)
    WHERE id=pg_temp.a(50)$$, 'foreign key');
SELECT pg_temp.must_fail('跨项目要点表',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_checkpoint_set_id=pg_temp.a(31)
    WHERE id=pg_temp.a(50)$$, 'foreign key');
SELECT pg_temp.must_fail('同项目另一批次的提案',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_proposal_id=pg_temp.a(41)
    WHERE id=pg_temp.a(51)$$, '提案不属于');
SELECT pg_temp.must_fail('另一项目的提案',
  $$UPDATE app.tender_jobs SET status='completed',finished_at=now(),result_proposal_id=pg_temp.a(42)
    WHERE id=pg_temp.a(51)$$, '提案不属于');
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='completed',finished_at=now(),
  result_checkpoint_set_id=pg_temp.a(30),pages_total=2,pages_done=2,segments_total=1,segments_done=1,
  cost_cny=1.25,candidate_bid_deadline=now() WHERE id=pg_temp.a(50)$$,1);
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='completed',finished_at=now(),
  result_proposal_id=pg_temp.a(40) WHERE id=pg_temp.a(51)$$,1);
SELECT pg_temp.ok('两类产物均能落库，候选时间未覆盖项目截标时间',
  (SELECT count(*)=2 FROM app.tender_jobs WHERE status='completed')
  AND (SELECT bid_deadline IS NULL FROM app.projects WHERE id=pg_temp.a(2)));
SELECT pg_temp.must_fail('完成后不能再改费用','UPDATE app.tender_jobs SET cost_cny=2','已结束');
ROLLBACK TO lifecycle;

-- 四、四级公平序。先单独放入乙，再验证排队时间优先于租户编号。
RESET ROLE;
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind)
VALUES (pg_temp.b(50),pg_temp.b(0),pg_temp.b(2),pg_temp.b(10),'extract_tender');
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind)
VALUES (pg_temp.a(50),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender');
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('第三级，乙先排队，先于编号更小的甲',
  (SELECT job_id=pg_temp.b(50) FROM app.dequeue_tender_job('w')));
ROLLBACK TO lifecycle;

-- 同一条语句确保创建时间完全相同，刻意以相反的编号顺序插入。
RESET ROLE;
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind) VALUES
  (pg_temp.b(50),pg_temp.b(0),pg_temp.b(2),pg_temp.b(10),'extract_tender'),
  (pg_temp.a(52),pg_temp.a(0),pg_temp.a(2),pg_temp.a(12),'extract_tender'),
  (pg_temp.a(51),pg_temp.a(0),pg_temp.a(2),pg_temp.a(11),'extract_tender'),
  (pg_temp.a(50),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender');
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('Web 无租户不可见', (SELECT count(*)=0 FROM app.tender_jobs));
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
SELECT pg_temp.ok('甲只见甲三条', (SELECT count(*)=3 AND bool_and(tenant_id=pg_temp.a(0)) FROM app.tender_jobs));
SELECT pg_temp.step('UPDATE app.tender_jobs SET cancel_requested_at=now() WHERE id=pg_temp.b(50)',0);
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant(pg_temp.b(0)::text);
SELECT pg_temp.ok('乙只见乙一条', (SELECT count(*)=1 AND bool_and(tenant_id=pg_temp.b(0)) FROM app.tender_jobs));
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('Worker 无租户不可见', (SELECT count(*)=0 FROM app.tender_jobs));
SELECT pg_temp.ok('第四级，编号小的甲优先，租户内同时间按任务编号',
  (SELECT tenant_id=pg_temp.a(0) AND job_id=pg_temp.a(50) FROM app.dequeue_tender_job('w',10)));
SAVEPOINT first_pick;
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
SELECT pg_temp.step($$UPDATE app.tender_jobs SET status='failed',finished_at=now() WHERE id=pg_temp.a(50)$$,1);
SELECT pg_temp.ok('第二级，甲已结束且仍有积压，未派发过的乙先领',
  (SELECT job_id=pg_temp.b(50) FROM app.dequeue_tender_job('w',3600)));
ROLLBACK TO first_pick;

-- 让乙也有历史派发记录，较甲更新，但没有活跃租约。第一级必须压过第二级。
RESET ROLE;
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind)
VALUES (pg_temp.b(51),pg_temp.b(0),pg_temp.b(2),pg_temp.b(11),'extract_tender');
-- 甲 50 沿用首次领取的 Worker 和租期，乙 51 先进入执行中再模拟失败。
UPDATE app.tender_jobs SET status='running',worker_id='w',lease_expires_at=now()+interval '10 seconds',attempt_count=1
 WHERE id IN (pg_temp.a(50),pg_temp.b(51));
UPDATE app.tender_jobs SET status='failed',finished_at=now(),dispatched_at=clock_timestamp()+interval '1 second'
 WHERE id=pg_temp.b(51);
SAVEPOINT newer_b;
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('第一级，乙历史派发更新，但甲仍在执行，先派给乙',
  (SELECT job_id=pg_temp.b(50) FROM app.dequeue_tender_job('w')));
ROLLBACK TO newer_b;
UPDATE app.tender_jobs SET status='failed',finished_at=now() WHERE id=pg_temp.a(50);
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('第二级，两边均已执行过且都空闲，先派给上次派发更早的甲',
  (SELECT job_id=pg_temp.a(51) FROM app.dequeue_tender_job('w')));
ROLLBACK TO newer_b;
UPDATE app.tender_jobs SET status='failed',finished_at=now(),dispatched_at=clock_timestamp()+interval '2 seconds'
 WHERE id=pg_temp.a(50);
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('第二级，反转历史时间后乙优先，不能仅凭租户编号排序',
  (SELECT job_id=pg_temp.b(50) FROM app.dequeue_tender_job('w')));
ROLLBACK TO lifecycle;

-- 五、退避、续领与回收。使用事务时间的相对值，无需等待。
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind,max_attempts)
VALUES (pg_temp.a(50),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender',2);
SET LOCAL ROLE app_worker;
SELECT pg_temp.step($$UPDATE app.tender_jobs SET available_at=now()+interval '1 minute'$$,1);
SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w')$$,0);
SELECT pg_temp.step('UPDATE app.tender_jobs SET available_at=now()',1);
SELECT pg_temp.ok('退避到期可领取', (SELECT job_id=pg_temp.a(50) FROM app.dequeue_tender_job('w')));
SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w2')$$,0);
SELECT pg_temp.step($$UPDATE app.tender_jobs SET lease_expires_at=now()-interval '1 second',
  started_at=now()-interval '1 minute',available_at=now()+interval '1 hour'$$,1);
SELECT pg_temp.step('SELECT * FROM app.reap_one_expired_tender_job()',0);
SELECT pg_temp.ok('租约过期且次数未用完，允许换人重领',
  (SELECT job_id=pg_temp.a(50) FROM app.dequeue_tender_job('private-host',10)));
SELECT pg_temp.ok('重领保留首次开始时间，续租并计次',
  (SELECT worker_id='private-host' AND attempt_count=2 AND started_at=now()-interval '1 minute'
    AND lease_expires_at=now()+interval '10 seconds' FROM app.tender_jobs));
SELECT pg_temp.step('SELECT * FROM app.reap_one_expired_tender_job()',0);
SELECT pg_temp.step($$UPDATE app.tender_jobs SET lease_expires_at=now()-interval '1 second'$$,1);
SELECT pg_temp.step($$SELECT * FROM app.dequeue_tender_job('w3')$$,0);
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('耗尽后跨租户回收只返回对应编号',
  (SELECT job_id=pg_temp.a(50) AND tenant_id=pg_temp.a(0) FROM app.reap_one_expired_tender_job()));
SELECT pg_temp.step('SELECT * FROM app.reap_one_expired_tender_job()',0);
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
SELECT pg_temp.ok('回收置失败，错误提示不含主机或 Worker 标识',
  (SELECT status='failed' AND finished_at IS NOT NULL AND error_message='任务处理超时且重试次数已用完'
     AND strpos(error_message,worker_id)=0 FROM app.tender_jobs));
SELECT pg_temp.must_fail('失败后不可再改', 'UPDATE app.tender_jobs SET error_message=NULL','已结束');
SET LOCAL ROLE app_web;
SELECT pg_temp.step($$INSERT INTO app.tender_jobs (tenant_id,project_id,batch_id,job_kind)
  VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(10),'extract_tender')$$,1);
SELECT pg_temp.ok('失败后同批次可以重新排队', (SELECT count(*)=1 FROM app.tender_jobs WHERE status='queued'));
ROLLBACK TO lifecycle;

-- 六、批量超时也只能逐条收回，过期时间相同时按编号。
RESET ROLE;
INSERT INTO app.tender_jobs (id,tenant_id,project_id,batch_id,job_kind,max_attempts)
SELECT pg_temp.a(n+40),pg_temp.a(0),pg_temp.a(2),pg_temp.a(n),'extract_tender',1
  FROM generate_series(10,12) AS n;
UPDATE app.tender_jobs SET status='running',attempt_count=1,worker_id='w',
  lease_expires_at=now()-CASE WHEN id=pg_temp.a(50) THEN interval '1 second' ELSE interval '2 seconds' END;
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('先收最早过期的两条中编号较小的任务',
  (SELECT job_id=pg_temp.a(51) FROM app.reap_one_expired_tender_job()));
SELECT pg_temp.ok('每次只回收一条', (SELECT count(*)=2 FROM app.tender_jobs WHERE status='running'));
SELECT pg_temp.ok('下次仍按过期时间优先',
  (SELECT job_id=pg_temp.a(52) FROM app.reap_one_expired_tender_job()));

ROLLBACK;
