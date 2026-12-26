-- 用演练项目构造草稿，在同一个保存点分别检查冻结和人工锁定。
BEGIN;
SELECT pg_temp.seed_two_tenants();
INSERT INTO app.projects (id, tenant_id, name, created_by, is_drill) VALUES
  ('a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000000',
   '要点四要素测试', 'a0000000-0000-0000-0000-000000000001', true);

SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
INSERT INTO app.checkpoint_sets (id, tenant_id, project_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000',
   'a0000000-0000-0000-0000-000000000006');
INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category,
                             severity, summary, content_hash, is_drill, source_refs_json)
SELECT tenant_id, project_id, id, gen_random_uuid(), 'CP-001', '报价与限价',
       'red', '不得超过最高限制单价', repeat('1', 64), true, '[]'::jsonb
  FROM app.checkpoint_sets WHERE id = 'a0000000-0000-0000-0000-000000000030';

SET LOCAL ROLE app_web;
SELECT pg_temp.ok('要点四要素默认是空对象',
  (SELECT structured_spec_json = '{}'::jsonb FROM app.checkpoints));
SELECT pg_temp.must_fail('要点四要素拒绝非对象',
  $q$UPDATE app.checkpoints SET structured_spec_json = '[]'::jsonb$q$, 'check constraint');
SELECT pg_temp.ok('Web 能更新草稿要点四要素',
  pg_temp.affected($q$UPDATE app.checkpoints SET structured_spec_json =
    '{"condition":"无前提","requirement":"不得超限","scope":"in_bid","proof_required":"none"}'::jsonb$q$) = 1);
SELECT pg_temp.ok('能读回写入的要求',
  (SELECT structured_spec_json ->> 'requirement' = '不得超限' FROM app.checkpoints));

SAVEPOINT draft;
SELECT pg_temp.step($q$UPDATE app.checkpoint_sets SET status = 'frozen_unlocked'$q$, 1);
SELECT pg_temp.must_fail('冻结后不能清空要点四要素',
  $q$UPDATE app.checkpoints SET structured_spec_json = '{}'::jsonb$q$, '不能再增删改');
ROLLBACK TO SAVEPOINT draft;
SELECT pg_temp.step($q$UPDATE app.checkpoints SET status = 'locked'$q$, 1);
SELECT pg_temp.step($q$UPDATE app.checkpoint_sets SET status = 'locked',
  locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()$q$, 1);
SELECT pg_temp.must_fail('锁定后不能清空要点四要素',
  $q$UPDATE app.checkpoints SET structured_spec_json = '{}'::jsonb$q$, '不能再增删改');
ROLLBACK;
