-- 第 3 批测试：要点表版本流转、冻结后禁改（N5 + P0-c）、终身编号不可改、招标变更提案、演练项目、租户隔离。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
-- 编号规则：…0010 招标文件批次（已封存）、…0011 招标变更批次（已封存）、…0012 投标文件批次（上传中）
--           …0020/0021 文件、…0006 甲的演练项目、…0030–0032 要点表版本、…0040+ 要点、…0050/0051 终身编号
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- ---------- 准备：批次和文件（超级用户写入；批次要先建、放文件、再封存） ----------
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', NULL, NULL, 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000011', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 1, '2026-12-10', 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', NULL, NULL, 'a0000000-0000-0000-0000-000000000001'),
  ('b0000000-0000-0000-0000-000000000010', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'tender_init', NULL, NULL, 'b0000000-0000-0000-0000-000000000001');
INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('a0000000-0000-0000-0000-000000000020', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010',
   '招标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 120),
  ('a0000000-0000-0000-0000-000000000021', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000011',
   '变更公告1.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/addendum/1.pdf', repeat('b', 64), 4),
  ('b0000000-0000-0000-0000-000000000020', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010',
   '乙-招标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('c', 64), 80);
UPDATE app.document_batches SET status = 'sealed'
 WHERE id IN ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000011', 'b0000000-0000-0000-0000-000000000010');
INSERT INTO app.projects (id, tenant_id, name, created_by, is_drill) VALUES
  ('a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000000', '甲-演练项目', 'a0000000-0000-0000-0000-000000000001', true);
INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('b0000000-0000-0000-0000-000000000030', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010');

-- ---------- 一、Worker 阶段 1 自动拆解：建草稿版本、写要点和限价 ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');

SELECT pg_temp.must_fail('要点表不能来自投标文件批次',
  $q$INSERT INTO app.checkpoint_sets (tenant_id, project_id, source_batch_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012')$q$,
  '只能来自已封存的招标文件或招标变更');
SELECT pg_temp.must_fail('正式项目的要点表必须注明来自哪个批次',
  $q$INSERT INTO app.checkpoint_sets (tenant_id, project_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002')$q$,
  '必须注明');
SELECT pg_temp.must_fail('新建版本不能直接是锁定状态',
  $q$INSERT INTO app.checkpoint_sets (tenant_id, project_id, source_batch_id, status) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', 'locked')$q$,
  '只能是草稿');

INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010');
SELECT pg_temp.ok('新建要点表是第 1 版，默认带 87 号令第五十九条的 4 条修正规则（仅供界面说明）',
  (SELECT version_no = 1
          AND jsonb_array_length(quote_correction_rules_json -> 'rules') = 4
          AND quote_correction_rules_json ->> 'purpose' = 'display_only'
     FROM app.checkpoint_sets WHERE id = 'a0000000-0000-0000-0000-000000000030'));
SELECT pg_temp.must_fail('同一项目不能同时有两个当前版本',
  $q$INSERT INTO app.checkpoint_sets (tenant_id, project_id, source_batch_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010')$q$,
  'checkpoint_sets_one_current');

INSERT INTO app.checkpoints (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
  ('a0000000-0000-0000-0000-000000000040', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   'a0000000-0000-0000-0000-000000000050', 'CP-001', '报价', 'red', '投标总价不得超过最高限价 385 万元', repeat('1', 64), false,
   '[{"doc_id": "a0000000-0000-0000-0000-000000000020", "page": 8}]'),
  ('a0000000-0000-0000-0000-000000000041', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
   'a0000000-0000-0000-0000-000000000051', 'CP-002', '资质', 'yellow', '具备等保三级测评资质', repeat('2', 64), false,
   '[{"doc_id": "a0000000-0000-0000-0000-000000000020", "page": 21}]');
SELECT pg_temp.ok('Worker 能往草稿里写要点', (SELECT count(*) FROM app.checkpoints) = 2);

SELECT pg_temp.must_fail('正式项目的要点必须注明招标原文出处',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-009', '格式', 'format', '无出处', repeat('9', 64), false, '[]')$q$,
  'check constraint');
SELECT pg_temp.must_fail('要点的演练标记必须和项目一致（复合外键）',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-009', '格式', 'format', '冒充演练', repeat('9', 64), true, '[]')$q$,
  'foreign key');
SELECT pg_temp.must_fail('同一版本里要点编号不能重复',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-001', '格式', 'format', '撞号', repeat('9', 64), false, '[{"page": 1}]')$q$,
  'duplicate key');
SELECT pg_temp.must_fail('同一版本里终身编号不能重复',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      'a0000000-0000-0000-0000-000000000050', 'CP-009', '格式', 'format', '撞终身编号', repeat('9', 64), false, '[{"page": 1}]')$q$,
  'duplicate key');
SELECT pg_temp.must_fail('严重级别只能是 red / yellow / commercial / format',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-009', '格式', 'orange', '乱写级别', repeat('9', 64), false, '[{"page": 1}]')$q$,
  'check constraint');

INSERT INTO app.tender_lot_limits (id, tenant_id, checkpoint_set_id, budget_amount, max_ceiling_price, source_doc_id, source_page) VALUES
  ('a0000000-0000-0000-0000-000000000060', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', 3900000.00, 3850000.00,
   'a0000000-0000-0000-0000-000000000020', 8);
SELECT pg_temp.ok('Worker 能写分包限价，单包默认编号 DEFAULT',
  (SELECT lot_code FROM app.tender_lot_limits WHERE id = 'a0000000-0000-0000-0000-000000000060') = 'DEFAULT');
SELECT pg_temp.must_fail('同一版本里同一分包不能有两条限价',
  $q$INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, max_ceiling_price) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', 100)$q$,
  'duplicate key');
SELECT pg_temp.must_fail('异常低价线不能高于最高限价',
  $q$INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, lot_code, max_ceiling_price, min_abnormal_price) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', '包2', 100, 200)$q$,
  'check constraint');
SELECT pg_temp.must_fail('限价不能是负数',
  $q$INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, lot_code, max_ceiling_price) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', '包2', -1)$q$,
  'check constraint');
SELECT pg_temp.must_fail('出处只写了文件、没写页码被拒',
  $q$INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, lot_code, max_ceiling_price, source_doc_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000030', '包2', 100, 'a0000000-0000-0000-0000-000000000020')$q$,
  'check constraint');
SELECT pg_temp.must_fail('Worker 不能锁定要点表',
  $q$UPDATE app.checkpoint_sets SET status = 'locked' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  'permission denied');

-- ---------- 二、Web 人工核对与锁定 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.must_fail('还有未确认的要点，不能锁定',
  $q$UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()
     WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  '未确认');
SELECT pg_temp.ok('草稿里可以改要点摘要',
  pg_temp.affected($q$UPDATE app.checkpoints SET summary = '具备网络安全等级保护三级测评资质', version = version + 1
     WHERE id = 'a0000000-0000-0000-0000-000000000041'$q$) = 1);
SELECT pg_temp.must_fail('Web 没有修改终身编号的权限',
  $q$UPDATE app.checkpoints SET lineage_id = gen_random_uuid() WHERE id = 'a0000000-0000-0000-0000-000000000041'$q$,
  'permission denied');
SELECT pg_temp.ok('逐条确认要点',
  pg_temp.affected($q$UPDATE app.checkpoints SET status = 'locked'
     WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000030'$q$) = 2);
SELECT pg_temp.must_fail('锁定时没记下是谁锁的被拒',
  $q$UPDATE app.checkpoint_sets SET status = 'locked' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  'check constraint');
SELECT pg_temp.ok('全部确认后能锁定',
  pg_temp.affected($q$UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()
     WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$) = 1);
SELECT pg_temp.must_fail('锁定后不能改要点',
  $q$UPDATE app.checkpoints SET summary = '偷偷改' WHERE id = 'a0000000-0000-0000-0000-000000000040'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('锁定后不能加要点',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-003', '格式', 'format', '后加的', repeat('3', 64), false, '[{"page": 3}]')$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('锁定后不能删要点',
  $q$DELETE FROM app.checkpoints WHERE id = 'a0000000-0000-0000-0000-000000000041'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('锁定后不能改最高限价',
  $q$UPDATE app.tender_lot_limits SET max_ceiling_price = 9999999 WHERE id = 'a0000000-0000-0000-0000-000000000060'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('锁定后不能改报价修正规则',
  $q$UPDATE app.checkpoint_sets SET quote_correction_rules_json = '{"rules": []}' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  '只能整体转为 superseded');
SELECT pg_temp.must_fail('锁定后不能退回草稿',
  $q$UPDATE app.checkpoint_sets SET status = 'draft' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  '只能整体转为 superseded');

-- ---------- 三、复制为新版本 ----------
SELECT pg_temp.step($q$UPDATE app.checkpoint_sets SET status = 'superseded' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$, 1);
SELECT pg_temp.step($q$INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
     ('a0000000-0000-0000-0000-000000000031', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010')$q$, 1);
SELECT pg_temp.step($q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json, status)
     SELECT tenant_id, project_id, 'a0000000-0000-0000-0000-000000000031', lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json, status
       FROM app.checkpoints WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000030'$q$, 2);
SELECT pg_temp.step($q$INSERT INTO app.tender_lot_limits (tenant_id, checkpoint_set_id, lot_code, budget_amount, max_ceiling_price, source_doc_id, source_page)
     SELECT tenant_id, 'a0000000-0000-0000-0000-000000000031', lot_code, budget_amount, max_ceiling_price, source_doc_id, source_page
       FROM app.tender_lot_limits WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000030'$q$, 1);
SELECT pg_temp.ok('复制为新版本：旧版转为被取代，新建第 2 版草稿，要点和限价原样复制、沿用终身编号',
  (SELECT version_no FROM app.checkpoint_sets WHERE id = 'a0000000-0000-0000-0000-000000000031') = 2
  AND (SELECT count(*) FROM app.checkpoints WHERE lineage_id = 'a0000000-0000-0000-0000-000000000050') = 2);
SELECT pg_temp.must_fail('被取代的版本什么都不能改',
  $q$UPDATE app.checkpoint_sets SET status = 'locked' WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  '已被新版本取代');

-- ---------- 四、未锁定就发起检查 → 自动冻结（P0-c；正式流程在第 4 批，这里直接改状态模拟） ----------
SELECT pg_temp.ok('草稿可以转为「未锁定但已冻结」',
  pg_temp.affected($q$UPDATE app.checkpoint_sets SET status = 'frozen_unlocked' WHERE id = 'a0000000-0000-0000-0000-000000000031'$q$) = 1);
SELECT pg_temp.must_fail('冻结后原地改要点被拒',
  $q$UPDATE app.checkpoints SET severity = 'format' WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000031' AND code = 'CP-001'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('冻结后改最高限价被拒',
  $q$UPDATE app.tender_lot_limits SET max_ceiling_price = 9999999 WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000031'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('冻结后改报价修正规则被拒',
  $q$UPDATE app.checkpoint_sets SET quote_correction_rules_json = '{"rules": []}' WHERE id = 'a0000000-0000-0000-0000-000000000031'$q$,
  '只能整体转为 superseded');
SELECT pg_temp.must_fail('冻结后不能再补锁定（要锁定请复制为新版本）',
  $q$UPDATE app.checkpoint_sets SET status = 'locked', locked_by = 'a0000000-0000-0000-0000-000000000001', locked_at = now()
     WHERE id = 'a0000000-0000-0000-0000-000000000031'$q$,
  '只能整体转为 superseded');

-- ---------- 五、招标变更提案 ----------
SELECT pg_temp.must_fail('招标变更提案只能来自招标变更批次',
  $q$INSERT INTO app.addendum_proposals (tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000031', 'a0000000-0000-0000-0000-000000000010')$q$,
  '只能来自已封存的招标变更批次');
SELECT pg_temp.must_fail('新建提案不能直接是已生效',
  $q$INSERT INTO app.addendum_proposals (tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id, status) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000031', 'a0000000-0000-0000-0000-000000000011', 'applied')$q$,
  '只能是 parsing');
INSERT INTO app.addendum_proposals (id, tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000070', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
   'a0000000-0000-0000-0000-000000000031', 'a0000000-0000-0000-0000-000000000011');
SELECT pg_temp.must_fail('同一份招标变更不能同时开两个提案',
  $q$INSERT INTO app.addendum_proposals (tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000031', 'a0000000-0000-0000-0000-000000000011')$q$,
  'duplicate key');

SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('变更内容每一条都必须带终身编号',
  $q$UPDATE app.addendum_proposals SET status = 'pending_confirm', diff_items_json = '[{"op": "modify", "summary": "限价改为 368 万"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'diff_items_have_lineage');
SELECT pg_temp.must_fail('终身编号格式不对被拒',
  $q$UPDATE app.addendum_proposals SET status = 'pending_confirm', diff_items_json = '[{"op": "modify", "lineage_id": "abc"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'diff_items_have_lineage');
SELECT pg_temp.must_fail('解析完却没写变更内容，不能转为待确认',
  $q$UPDATE app.addendum_proposals SET status = 'pending_confirm' WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'check constraint');
SELECT pg_temp.ok('Worker 解析完写入变更内容，转为待确认',
  pg_temp.affected($q$UPDATE app.addendum_proposals SET status = 'pending_confirm',
     diff_items_json = '[{"op": "modify", "lineage_id": "a0000000-0000-0000-0000-000000000050", "summary": "投标总价不得超过最高限价 368 万元"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$) = 1);
SELECT pg_temp.must_fail('Worker 不能代人确认生效（记不了确认人）',
  $q$UPDATE app.addendum_proposals SET status = 'applied' WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'check constraint');

SET LOCAL ROLE app_web;
SELECT pg_temp.ok('Web 人工确认后生效',
  pg_temp.affected($q$UPDATE app.addendum_proposals SET status = 'applied', confirmed_by = 'a0000000-0000-0000-0000-000000000001', confirmed_at = now()
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$) = 1);
SELECT pg_temp.must_fail('已生效的提案不能退回待确认',
  $q$UPDATE app.addendum_proposals SET status = 'pending_confirm' WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  '只能在结标清理时清空');

SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('结标清理：Worker 能清空已生效提案的变更内容',
  pg_temp.affected($q$UPDATE app.addendum_proposals SET diff_items_json = NULL WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$) = 1);
SELECT pg_temp.must_fail('清空后不能再写回内容',
  $q$UPDATE app.addendum_proposals SET diff_items_json = '[]' WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  '只能在结标清理时清空');

-- ---------- 六、演练项目 ----------
SELECT pg_temp.step($q$INSERT INTO app.checkpoint_sets (id, tenant_id, project_id) VALUES
     ('a0000000-0000-0000-0000-000000000032', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006')$q$, 1);
SELECT pg_temp.step($q$INSERT INTO app.checkpoints (id, tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill) VALUES
     ('a0000000-0000-0000-0000-000000000042', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000006', 'a0000000-0000-0000-0000-000000000032',
      gen_random_uuid(), 'CP-001', '报价', 'red', '手填：最高限价 358 万', repeat('4', 64), true)$q$, 1);
SELECT pg_temp.ok('演练项目没有招标文件也能建要点表，要点可以不注明出处',
  true);

-- ---------- 七、租户隔离 ----------
SELECT pg_temp.ok('甲看不到乙的要点表', NOT EXISTS (SELECT 1 FROM app.checkpoint_sets WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000'));
SELECT pg_temp.must_fail('甲不能往乙的要点表里加要点',
  $q$INSERT INTO app.checkpoints (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category, severity, summary, content_hash, is_drill, source_refs_json) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000030',
      gen_random_uuid(), 'CP-001', '报价', 'red', '越权', repeat('5', 64), false, '[{"page": 1}]')$q$,
  '找不到这个要点表版本');

-- ---------- 八、超级用户也绕不过的规则 ----------
RESET ROLE;
SELECT pg_temp.must_fail('连超级用户也不能改要点的终身编号（草稿里也不行）',
  $q$UPDATE app.checkpoints SET lineage_id = gen_random_uuid() WHERE id = 'a0000000-0000-0000-0000-000000000042'$q$,
  '终身编号');
SELECT pg_temp.must_fail('连超级用户也不能改冻结版本里的要点',
  $q$UPDATE app.checkpoints SET summary = '超级用户偷改' WHERE checkpoint_set_id = 'a0000000-0000-0000-0000-000000000031' AND code = 'CP-001'$q$,
  '不能再增删改');
SELECT pg_temp.must_fail('连超级用户也不能删除被取代的版本',
  $q$DELETE FROM app.checkpoint_sets WHERE id = 'a0000000-0000-0000-0000-000000000030'$q$,
  '不能删除');

ROLLBACK;
