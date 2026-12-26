-- 用演练项目构造草稿，在同一个保存点分别检查冻结和人工锁定。
BEGIN;
SELECT pg_temp.seed_two_tenants();
INSERT INTO app.projects (id, tenant_id, name, created_by, is_drill) VALUES
  ('a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000000',
   '分项限价测试', 'a0000000-0000-0000-0000-000000000001', true);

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
INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, max_ceiling_price) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', 1000);

SET LOCAL ROLE app_web;
SELECT pg_temp.ok('分项单价表默认是空数组',
  (SELECT unit_price_limits_json = '[]'::jsonb FROM app.tender_lot_limits));
SELECT pg_temp.must_fail('分项单价表拒绝非数组',
  $q$UPDATE app.tender_lot_limits SET unit_price_limits_json = '{}'::jsonb$q$, 'check constraint');
SELECT pg_temp.ok('Web 能更新草稿分项单价表',
  pg_temp.affected($q$UPDATE app.tender_lot_limits SET unit_price_limits_json =
    '[{"item_name":"隔断","max_unit_price_yuan":"107.49"}]'::jsonb$q$) = 1);
SELECT pg_temp.ok('能读回写入的单价',
  (SELECT unit_price_limits_json #>> '{0,max_unit_price_yuan}' = '107.49' FROM app.tender_lot_limits));

SAVEPOINT draft;
SELECT pg_temp.step($q$UPDATE app.checkpoint_sets SET status = 'frozen_unlocked'$q$, 1);
SELECT pg_temp.must_fail('冻结后不能清空分项单价表',
  $q$UPDATE app.tender_lot_limits SET unit_price_limits_json = '[]'::jsonb$q$, '不能再增删改');
ROLLBACK TO SAVEPOINT draft;
SELECT pg_temp.step($q$UPDATE app.checkpoints SET status = 'locked'$q$, 1);
SELECT pg_temp.step($q$UPDATE app.checkpoint_sets SET status = 'locked',
  locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()$q$, 1);
SELECT pg_temp.must_fail('锁定后不能清空分项单价表',
  $q$UPDATE app.tender_lot_limits SET unit_price_limits_json = '[]'::jsonb$q$, '不能再增删改');
ROLLBACK;
