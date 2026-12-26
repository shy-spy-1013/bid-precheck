-- 第 3 批补充测试：截标时间字段与两类变更规则。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- 准备：已封存的招标文件和招标变更批次、一个草稿要点表（超级用户写入）
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', NULL, NULL, 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000011', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 1, '2026-12-10', 'a0000000-0000-0000-0000-000000000001');
INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', '招标文件.pdf',
   'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 120),
  ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000011', '变更公告1.pdf',
   'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/addendum/1.pdf', repeat('b', 64), 4);
UPDATE app.document_batches SET status = 'sealed' WHERE tenant_id = 'a0000000-0000-0000-0000-000000000000';
INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010');
INSERT INTO app.addendum_proposals (id, tenant_id, project_id, base_checkpoint_set_id, addendum_batch_id) VALUES
  ('a0000000-0000-0000-0000-000000000070', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
   'a0000000-0000-0000-0000-000000000030', 'a0000000-0000-0000-0000-000000000011');

-- ---------- 一、截标时间字段 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.step($q$UPDATE app.projects SET bid_deadline = '2027-01-10 09:30:00+08'
   WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$, 1);
SELECT pg_temp.ok('Web 能记录截标时间，带时区（北京时间 9:30 存进去取出来还是 9:30）',
  (SELECT to_char(bid_deadline AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI')
     FROM app.projects WHERE id = 'a0000000-0000-0000-0000-000000000002') = '2027-01-10 09:30');
SELECT pg_temp.ok('甲改不到乙项目的截标时间',
  pg_temp.affected($q$UPDATE app.projects SET bid_deadline = now() WHERE id = 'b0000000-0000-0000-0000-000000000002'$q$) = 0);

SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('Worker 不能直接改截标时间（要由人确认）',
  $q$UPDATE app.projects SET bid_deadline = now() WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$,
  'permission denied');

-- ---------- 二、两类变更 ----------
SELECT pg_temp.ok('一次变更里同时有要点类（带终身编号）和项目信息类（写明字段、不带终身编号）',
  pg_temp.affected($q$UPDATE app.addendum_proposals SET status = 'pending_confirm', diff_items_json = '[
       {"kind": "checkpoint",   "op": "modify", "lineage_id": "a0000000-0000-0000-0000-000000000050", "summary": "最高限价改为 368 万元"},
       {"kind": "project_info", "field": "bid_deadline", "old": "2027-01-10T09:30:00+08:00", "new": "2027-01-17T09:30:00+08:00"}
     ]' WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$) = 1);
SELECT pg_temp.ok('没写 kind 的按要点类处理（带终身编号就能过）',
  pg_temp.affected($q$UPDATE app.addendum_proposals SET diff_items_json = '[{"op": "add", "lineage_id": "a0000000-0000-0000-0000-000000000052"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$) = 1);
SELECT pg_temp.must_fail('要点类变更仍然必须带终身编号',
  $q$UPDATE app.addendum_proposals SET diff_items_json = '[{"kind": "checkpoint", "op": "modify", "summary": "无编号"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'diff_items_have_lineage');
SELECT pg_temp.must_fail('项目信息类变更必须写明改的是哪个字段',
  $q$UPDATE app.addendum_proposals SET diff_items_json = '[{"kind": "project_info", "new": "2027-01-17"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'diff_items_have_lineage');
SELECT pg_temp.must_fail('不认识的变更类别被拒',
  $q$UPDATE app.addendum_proposals SET diff_items_json = '[{"kind": "other", "field": "x"}]'
     WHERE id = 'a0000000-0000-0000-0000-000000000070'$q$,
  'diff_items_have_lineage');

ROLLBACK;
