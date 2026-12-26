-- 第 5 批测试：操作记录主表只追加、副表结标可删、演练不写、指纹对得上、租户隔离。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
BEGIN;
SELECT pg_temp.seed_two_tenants();
INSERT INTO app.projects (id, tenant_id, name, created_by, is_drill) VALUES
  ('a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000000', '甲-演练项目', 'a0000000-0000-0000-0000-000000000001', true);

-- ---------- 一、Web 写操作记录 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');

SELECT pg_temp.ok('人工判误报：先写主表（数据库算内容指纹），再写副表',
  pg_temp.affected($q$INSERT INTO app.audit_logs (id, tenant_id, project_id, target_type, target_id, action, operator_id, reason, payload_sha256, created_at) VALUES
     ('a0000000-0000-0000-0000-0000000000e0', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
      'review_finding', gen_random_uuid(), 'override', 'a0000000-0000-0000-0000-000000000001', '第 46 页有等保三级证书',
      app.payload_sha256('{"before": {"disposition": "open"}, "after": {"disposition": "overruled_false_positive"}}'), '2020-01-01')$q$) = 1
  AND pg_temp.affected($q$INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-0000000000e0',
      '{"after": {"disposition": "overruled_false_positive"}, "before": {"disposition": "open"}}')$q$) = 1);
SELECT pg_temp.ok('时间由数据库定：客户端倒填的 2020 年被改成当前时间',
  (SELECT created_at FROM app.audit_logs WHERE id = 'a0000000-0000-0000-0000-0000000000e0') = now());
SELECT pg_temp.must_fail('副表内容和主表指纹对不上被拒（内容被改过）',
  $q$INSERT INTO app.audit_logs (id, tenant_id, project_id, target_type, target_id, action, operator_id, payload_sha256) VALUES
     ('a0000000-0000-0000-0000-0000000000e1', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
      'checkpoint', gen_random_uuid(), 'edit', 'a0000000-0000-0000-0000-000000000001', app.payload_sha256('{"after": "限价 385 万"}'));
     INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-0000000000e1', '{"after": "限价 358 万"}')$q$,
  '指纹对不上');
SELECT pg_temp.must_fail('先写副表、后写主表被拒',
  $q$INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', gen_random_uuid(), '{}')$q$,
  '要先写主表');
SELECT pg_temp.must_fail('主表没记指纹，就不能挂副表内容',
  $q$INSERT INTO app.audit_logs (id, tenant_id, project_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-0000000000e2', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
      'document', gen_random_uuid(), 'upload', 'a0000000-0000-0000-0000-000000000001');
     INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-0000000000e2', '{}')$q$,
  '没有记内容指纹');
SELECT pg_temp.must_fail('副表的项目必须和主表一致',
  $q$INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-0000000000e0',
      '{"after": {"disposition": "overruled_false_positive"}, "before": {"disposition": "open"}}')$q$,
  '对不上');
SELECT pg_temp.must_fail('一条主记录只能有一份副表内容',
  $q$INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-0000000000e0',
      '{"after": {"disposition": "overruled_false_positive"}, "before": {"disposition": "open"}}')$q$,
  'duplicate key');

SELECT pg_temp.must_fail('演练项目不写操作记录',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'checkpoint', gen_random_uuid(), 'edit', 'a0000000-0000-0000-0000-000000000001')$q$,
  '演练项目不写操作记录');
SELECT pg_temp.must_fail('人工放行必须写理由',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action, operator_id, reason) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'review_finding', gen_random_uuid(), 'human_approve', 'a0000000-0000-0000-0000-000000000001', '  ')$q$,
  'check constraint');
SELECT pg_temp.must_fail('人工操作必须记操作人（只有继承、结标清理可以是系统自动）',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'checkpoint_set', gen_random_uuid(), 'lock')$q$,
  'check constraint');
SELECT pg_temp.must_fail('专用动作只能落在对应对象上（「锁定」记到了问题上被拒）',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'review_finding', gen_random_uuid(), 'lock', 'a0000000-0000-0000-0000-000000000001')$q$,
  'check constraint');
SELECT pg_temp.must_fail('项目里的操作必须写项目（只有针对账号本身的操作可以不写）',
  $q$INSERT INTO app.audit_logs (tenant_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'checkpoint', gen_random_uuid(), 'edit', 'a0000000-0000-0000-0000-000000000001')$q$,
  'check constraint');
SELECT pg_temp.ok('针对账号本身的操作（停用账号）不挂项目',
  pg_temp.affected($q$INSERT INTO app.audit_logs (tenant_id, target_type, target_id, action, operator_id, reason) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'user', 'a0000000-0000-0000-0000-000000000001', 'edit', 'a0000000-0000-0000-0000-000000000001', '离职停用')$q$) = 1);
SELECT pg_temp.must_fail('操作人不能是别的租户的人（复合外键）',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'checkpoint', gen_random_uuid(), 'edit', 'b0000000-0000-0000-0000-000000000001')$q$,
  'foreign key');

-- ---------- 二、只追加：改、删、清空都不行 ----------
SELECT pg_temp.must_fail('Web 不能改操作记录', $q$UPDATE app.audit_logs SET reason = '改掉' WHERE id = 'a0000000-0000-0000-0000-0000000000e0'$q$, 'permission denied');
SELECT pg_temp.must_fail('Web 不能删操作记录', $q$DELETE FROM app.audit_logs WHERE id = 'a0000000-0000-0000-0000-0000000000e0'$q$, 'permission denied');
SELECT pg_temp.must_fail('Web 不能删副表内容', $q$DELETE FROM app.audit_log_payloads$q$, 'permission denied');
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('Worker 不能改操作记录', $q$UPDATE app.audit_logs SET reason = '改掉'$q$, 'permission denied');
SELECT pg_temp.must_fail('Worker 不能清空操作记录', 'TRUNCATE app.audit_logs CASCADE', 'permission denied');
SELECT pg_temp.must_fail('Worker 不能改副表内容', $q$UPDATE app.audit_log_payloads SET before_after_json = '{}'$q$, 'permission denied');
SELECT pg_temp.must_fail('项目还没标记结标清理，Worker 也不能删副表内容',
  $q$DELETE FROM app.audit_log_payloads WHERE audit_log_id = 'a0000000-0000-0000-0000-0000000000e0'$q$,
  '还没标记结标清理');
SELECT pg_temp.ok('系统自动继承：Worker 写操作记录，可以不记操作人',
  pg_temp.affected($q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'review_finding', gen_random_uuid(), 'inherit')$q$) = 1);

RESET ROLE;
SELECT pg_temp.must_fail('连超级用户也不能改操作记录', $q$UPDATE app.audit_logs SET reason = '改掉'$q$, '只能新增');
SELECT pg_temp.must_fail('连超级用户也不能删操作记录', 'DELETE FROM app.audit_logs', '只能新增');
SELECT pg_temp.must_fail('连超级用户也不能清空操作记录', 'TRUNCATE app.audit_logs CASCADE', '只能新增');
SELECT pg_temp.must_fail('连超级用户也不能改副表内容', $q$UPDATE app.audit_log_payloads SET before_after_json = '{}'$q$, '不能修改');
SELECT pg_temp.must_fail('连超级用户也不能清空副表', 'TRUNCATE app.audit_log_payloads', '不能修改或清空');

-- ---------- 三、结标清理 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.step($q$UPDATE app.projects SET purged_at = now() WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$, 1);
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('标记结标清理后，Worker 能物理删除副表内容',
  pg_temp.affected($q$DELETE FROM app.audit_log_payloads WHERE project_id = 'a0000000-0000-0000-0000-000000000002'$q$) = 1);
SELECT pg_temp.ok('（续）主表记录原封不动，内容指纹还在（日后可凭指纹证明当时的内容）',
  (SELECT reason = '第 46 页有等保三级证书'
          AND payload_sha256 = app.payload_sha256('{"before": {"disposition": "open"}, "after": {"disposition": "overruled_false_positive"}}')
     FROM app.audit_logs WHERE id = 'a0000000-0000-0000-0000-0000000000e0'));

-- ---------- 四、租户隔离 ----------
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('没设租户：主表、副表都读到 0 行',
  (SELECT count(*) FROM app.audit_logs) + (SELECT count(*) FROM app.audit_log_payloads) = 0);
SELECT pg_temp.as_tenant('b0000000-0000-0000-0000-000000000000');
SELECT pg_temp.ok('乙看不到甲的操作记录', (SELECT count(*) FROM app.audit_logs) = 0);
SELECT pg_temp.must_fail('乙不能以甲的名义写操作记录（不挂项目的账号操作，由租户隔离策略拦下）',
  $q$INSERT INTO app.audit_logs (tenant_id, target_type, target_id, action, operator_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'user', 'a0000000-0000-0000-0000-000000000001', 'edit', 'a0000000-0000-0000-0000-000000000001')$q$,
  'row-level security');
SELECT pg_temp.must_fail('乙不能给甲的项目写操作记录（看不到这个项目）',
  $q$INSERT INTO app.audit_logs (tenant_id, project_id, target_type, target_id, action) VALUES
     ('b0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'review_finding', gen_random_uuid(), 'inherit')$q$,
  '找不到这个项目');

ROLLBACK;
