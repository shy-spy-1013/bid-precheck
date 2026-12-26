-- 第 2 批测试：上传批次编号与状态流转、文件路径与归属、逐页解析约束、检索切片、租户隔离。
-- 测试小工具和演示数据见 _setup.psql；整个文件在一个事务里，最后 ROLLBACK。
-- 编号规则（在 _setup 基础上）：…0010–0014 批次、…0020–0022 文件、…0005 甲的第二个项目
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- 乙租户的一套已封存数据（超级用户写入），用来测甲看不看得到
INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by) VALUES
  ('b0000000-0000-0000-0000-000000000010', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'bid', 'b0000000-0000-0000-0000-000000000001');
INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('b0000000-0000-0000-0000-000000000020', 'b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010',
   '乙-投标文件.pdf', 'tenants/b0000000-0000-0000-0000-000000000000/projects/b0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('b', 64), 10);
UPDATE app.document_batches SET status = 'sealed' WHERE id = 'b0000000-0000-0000-0000-000000000010';
INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
  ('b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000020', 1);
INSERT INTO app.document_chunks (tenant_id, project_id, document_id, page_no, chunk_index, chunk_text, tsv, tokenizer_version) VALUES
  ('b0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000020', 1, 0,
   '乙的机密内容', to_tsvector('simple', '乙 的 机密 内容'), 'v0');

-- ---------- 一、Web 账号建批次 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');

INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, batch_no, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000010', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', 99, 'a0000000-0000-0000-0000-000000000001');
SELECT pg_temp.ok('批次编号由数据库分配：第一个招标文件批次是 1（客户端传的 99 被覆盖）',
  (SELECT batch_no FROM app.document_batches WHERE id = 'a0000000-0000-0000-0000-000000000010') = 1);

INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000013', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', 'a0000000-0000-0000-0000-000000000001'),
  ('a0000000-0000-0000-0000-000000000012', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', 'a0000000-0000-0000-0000-000000000001');
SELECT pg_temp.ok('同一项目同一类型的第二个批次是 2；投标文件批次单独编号，从 1 开始',
  (SELECT batch_no FROM app.document_batches WHERE id = 'a0000000-0000-0000-0000-000000000013') = 2
  AND (SELECT batch_no FROM app.document_batches WHERE id = 'a0000000-0000-0000-0000-000000000012') = 1);

SELECT pg_temp.must_fail('新建批次不能直接是封存状态',
  $q$INSERT INTO app.document_batches (tenant_id, project_id, batch_type, status, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', 'sealed', 'a0000000-0000-0000-0000-000000000001')$q$,
  '只能是 uploading');
SELECT pg_temp.must_fail('招标变更不填序号和发文日期被拒',
  $q$INSERT INTO app.document_batches (tenant_id, project_id, batch_type, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 'a0000000-0000-0000-0000-000000000001')$q$,
  'check constraint');
SELECT pg_temp.must_fail('招标文件批次填了变更序号被拒',
  $q$INSERT INTO app.document_batches (tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'tender_init', 1, '2026-12-01', 'a0000000-0000-0000-0000-000000000001')$q$,
  'check constraint');

INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000011', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 1, '2026-12-01', 'a0000000-0000-0000-0000-000000000001');
SELECT pg_temp.must_fail('同一项目的招标变更序号不能重复',
  $q$INSERT INTO app.document_batches (tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 1, '2026-12-05', 'a0000000-0000-0000-0000-000000000001')$q$,
  'duplicate key');
SELECT pg_temp.step($q$UPDATE app.document_batches SET status = 'aborted' WHERE id = 'a0000000-0000-0000-0000-000000000011'$q$, 1);
SELECT pg_temp.step($q$INSERT INTO app.document_batches (id, tenant_id, project_id, batch_type, addendum_seq, official_issued_date, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000014', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'addendum', 1, '2026-12-01', 'a0000000-0000-0000-0000-000000000001')$q$, 1);
SELECT pg_temp.ok('放弃的招标变更，序号可以重新用',
  true);
SELECT pg_temp.must_fail('空批次不能封存',
  $q$UPDATE app.document_batches SET status = 'sealed' WHERE id = 'a0000000-0000-0000-0000-000000000012'$q$,
  '空批次不能封存');
SELECT pg_temp.must_fail('Web 不能改批次编号',
  $q$UPDATE app.document_batches SET batch_no = 7 WHERE id = 'a0000000-0000-0000-0000-000000000012'$q$,
  'permission denied');

-- ---------- 二、Web 账号上传文件 ----------
SELECT pg_temp.must_fail('文件路径指向乙租户的目录被拒',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', 'x.pdf',
      'tenants/b0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/x.pdf', repeat('a', 64), 3)$q$,
  'check constraint');
SELECT pg_temp.must_fail('文件路径是随手写的（不带租户、项目目录）被拒',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', 'x.pdf',
      'x.pdf', repeat('a', 64), 3)$q$,
  'check constraint');
SELECT pg_temp.must_fail('文件指纹 sha256 格式不对被拒',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', 'x.pdf',
      'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/x.pdf', 'abc', 3)$q$,
  'check constraint');

INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
  ('a0000000-0000-0000-0000-000000000020', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010',
   '招标文件.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/1.pdf', repeat('a', 64), 120),
  ('a0000000-0000-0000-0000-000000000021', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012',
   '技术标.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/bid/1.pdf', repeat('c', 64), 300);
SELECT pg_temp.ok('路径、指纹都对的文件能正常上传', (SELECT count(*) FROM app.documents) = 2);

INSERT INTO app.projects (id, tenant_id, name, created_by) VALUES
  ('a0000000-0000-0000-0000-000000000005', 'a0000000-0000-0000-0000-000000000000', '甲-另一个项目', 'a0000000-0000-0000-0000-000000000001');
SELECT pg_temp.must_fail('文件挂到另一个项目的批次上被拒（复合外键）',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000005', 'a0000000-0000-0000-0000-000000000010', 'x.pdf',
      'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000005/x.pdf', repeat('a', 64), 3)$q$,
  'foreign key');
SELECT pg_temp.must_fail('甲把文件挂到乙的批次上被拒（甲根本看不到乙的批次）',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'b0000000-0000-0000-0000-000000000010', 'x.pdf',
      'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/y.pdf', repeat('a', 64), 3)$q$,
  '找不到这个批次');
SELECT pg_temp.step($q$INSERT INTO app.documents (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000022', 'a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000012',
      '传错了.pdf', 'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/bid/2.pdf', repeat('d', 64), 5)$q$, 1);
SELECT pg_temp.step($q$DELETE FROM app.documents WHERE id = 'a0000000-0000-0000-0000-000000000022'$q$, 1);
SELECT pg_temp.ok('上传中的批次可以删掉传错的文件',
  true);

-- ---------- 三、封存 ----------
SELECT pg_temp.ok('有文件的批次能封存',
  pg_temp.affected($q$UPDATE app.document_batches SET status = 'sealed' WHERE id = 'a0000000-0000-0000-0000-000000000010'$q$) = 1);
SELECT pg_temp.must_fail('封存后不能再加文件',
  $q$INSERT INTO app.documents (tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000010', '后补.pdf',
      'tenants/a0000000-0000-0000-0000-000000000000/projects/a0000000-0000-0000-0000-000000000002/tender/2.pdf', repeat('e', 64), 3)$q$,
  '不能再增删文件');
SELECT pg_temp.must_fail('封存后不能删文件',
  $q$DELETE FROM app.documents WHERE id = 'a0000000-0000-0000-0000-000000000020'$q$,
  '不能再增删文件');
SELECT pg_temp.must_fail('封存后不能退回上传中',
  $q$UPDATE app.document_batches SET status = 'uploading' WHERE id = 'a0000000-0000-0000-0000-000000000010'$q$,
  '不能再修改');
SELECT pg_temp.must_fail('放弃后也不能再改',
  $q$UPDATE app.document_batches SET status = 'sealed' WHERE id = 'a0000000-0000-0000-0000-000000000011'$q$,
  '不能再修改');
SELECT pg_temp.must_fail('Web 不能写解析结果',
  $q$INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000020', 1)$q$,
  'permission denied');
SELECT pg_temp.must_fail('Web 读不到检索切片', 'SELECT * FROM app.document_chunks', 'permission denied');
SELECT pg_temp.ok('甲看不到乙的批次、文件、解析页',
  NOT EXISTS (SELECT 1 FROM app.document_batches WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000')
  AND NOT EXISTS (SELECT 1 FROM app.documents WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000')
  AND (SELECT count(*) FROM app.document_pages) = 0);

-- ---------- 四、Worker 逐页解析 ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('还没封存的批次（投标文件）不能开始解析',
  $q$INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000021', 1)$q$,
  '还没封存');
SELECT pg_temp.ok('封存批次里的文件能开始解析',
  pg_temp.affected($q$INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000020', 1),
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000020', 2)$q$) = 2);
SELECT pg_temp.must_fail('甲的 Worker 不能给乙的文件写解析页',
  $q$INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'b0000000-0000-0000-0000-000000000020', 2)$q$,
  '找不到这个文件');
SELECT pg_temp.must_fail('同一文件的同一页不能有两条',
  $q$INSERT INTO app.document_pages (tenant_id, document_id, page_no) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000020', 1)$q$,
  'duplicate key');
SELECT pg_temp.must_fail('旧路线名 pymupdf 已停用被拒（第 7 批迁移，Schema v1.10）',
  $q$UPDATE app.document_pages SET parse_route = 'pymupdf'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020' AND page_no = 1$q$,
  'check constraint');
SELECT pg_temp.must_fail('标成解析成功却没有页面指纹被拒',
  $q$UPDATE app.document_pages SET parse_status = 'ok', parse_route = 'native'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020' AND page_no = 1$q$,
  'check constraint');
SELECT pg_temp.ok('有路线、有指纹的页能标成解析成功',
  pg_temp.affected($q$UPDATE app.document_pages
     SET parse_status = 'ok', parse_route = 'native', page_content_sha256 = repeat('f', 64),
         extracted_text = '第一章 招标公告', bbox_index_json = '[]'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020' AND page_no = 1$q$) = 1);
SELECT pg_temp.must_fail('视觉模型解析的页带文字坐标被拒',
  $q$UPDATE app.document_pages SET parse_route = 'vlm', bbox_index_json = '[]'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020' AND page_no = 2$q$,
  'check constraint');
SELECT pg_temp.must_fail('标成解析失败却不写原因被拒',
  $q$UPDATE app.document_pages SET parse_status = 'fast_fail'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020' AND page_no = 2$q$,
  'check constraint');

-- ---------- 五、Worker 写检索切片 ----------
SELECT pg_temp.ok('Worker 能写切片',
  pg_temp.affected($q$INSERT INTO app.document_chunks
     (tenant_id, project_id, document_id, page_no, chunk_index, chunk_text, tsv, tokenizer_version) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'a0000000-0000-0000-0000-000000000020', 1, 0,
      '投标人须具备网络安全等级保护三级测评资质，所投 NGFW-6000 型防火墙须满足 GB/T 22239-2019。',
      to_tsvector('simple', '投标人 须 具备 网络安全 等级保护 三级 测评 资质 所投 NGFW-6000 型 防火墙 须 满足 GB/T 22239-2019'),
      'jieba-0.42+dict-v0')$q$) = 1);
SELECT pg_temp.ok('中文全文检索能查到（等级保护 且 三级）',
  (SELECT count(*) FROM app.document_chunks WHERE tsv @@ to_tsquery('simple', '等级保护 & 三级')) = 1);
-- 注意：「NGFW6000」对「NGFW-6000」的词相似度只有 0.583，低于默认阈值 0.6，匹配不上。
-- 型号匹配要在检索代码里先统一写法（去掉连字符、空格）或调阈值，写检索代码时再定；这里只验证索引和运算符能用。
SELECT pg_temp.ok('型号写法不同也能匹配到（「NGFW 6000」≈「NGFW-6000」，按词相似度）',
  (SELECT count(*) FROM app.document_chunks WHERE 'NGFW 6000' <% chunk_text) = 1);
SELECT pg_temp.ok('甲的 Worker 看不到乙的切片（乙的内容一个字也查不到）',
  (SELECT count(*) FROM app.document_chunks WHERE chunk_text LIKE '%乙的机密%') = 0
  AND NOT EXISTS (SELECT 1 FROM app.document_chunks WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000'));
SELECT pg_temp.must_fail('有向量却没写是哪个模型算的被拒',
  $q$UPDATE app.document_chunks SET embedding = '[0.1, 0.2, 0.3]'
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020'$q$,
  'check constraint');
SELECT pg_temp.must_fail('切片挂到别的项目被拒（复合外键）',
  $q$INSERT INTO app.document_chunks
     (tenant_id, project_id, document_id, page_no, chunk_index, chunk_text, tsv, tokenizer_version) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000005', 'a0000000-0000-0000-0000-000000000020', 1, 1,
      'x', to_tsvector('simple', 'x'), 'v0')$q$,
  'foreign key');
SELECT pg_temp.must_fail('Worker 不能建上传批次',
  $q$INSERT INTO app.document_batches (tenant_id, project_id, batch_type, created_by) VALUES
     ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002', 'bid', 'a0000000-0000-0000-0000-000000000001')$q$,
  'permission denied');
SELECT pg_temp.must_fail('Worker 不能封存批次',
  $q$UPDATE app.document_batches SET status = 'sealed' WHERE id = 'a0000000-0000-0000-0000-000000000012'$q$,
  'permission denied');
SELECT pg_temp.step($q$UPDATE app.document_pages SET extracted_text = NULL, bbox_index_json = NULL
     WHERE document_id = 'a0000000-0000-0000-0000-000000000020'$q$, 2);
SELECT pg_temp.step($q$DELETE FROM app.document_chunks WHERE project_id = 'a0000000-0000-0000-0000-000000000002'$q$, 1);
SELECT pg_temp.ok('结标清理：Worker 能清空页面正文和坐标、删掉切片',
  true);

-- ---------- 六、超级用户也绕不过的规则 ----------
RESET ROLE;
SELECT pg_temp.must_fail('连超级用户也不能修改已上传的文件记录',
  $q$UPDATE app.documents SET file_name = '改名.pdf' WHERE id = 'a0000000-0000-0000-0000-000000000021'$q$,
  '不能修改');
SELECT pg_temp.must_fail('连超级用户也不能改已封存的批次',
  $q$UPDATE app.document_batches SET created_by = 'a0000000-0000-0000-0000-000000000001'
     WHERE id = 'a0000000-0000-0000-0000-000000000010'$q$,
  '不能再修改');
SELECT pg_temp.must_fail('上传中的批次也只能改状态和变更序号、日期（改创建人被拒）',
  $q$UPDATE app.document_batches SET created_by = 'a0000000-0000-0000-0000-000000000001', batch_no = 5
     WHERE id = 'a0000000-0000-0000-0000-000000000012'$q$,
  '只能修改状态');

ROLLBACK;
