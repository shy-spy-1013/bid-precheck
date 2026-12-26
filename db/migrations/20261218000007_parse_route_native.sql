-- 第 7 批：document_pages.parse_route 取值 'pymupdf' 改为与具体库无关的 'native'（原生文字层）
-- 依据：原生文字层解析采用 pypdfium2（BSD-3 / Apache-2.0），字段值与具体解析库解耦。
-- 不迁移旧数据：截至本批，库里还没有任何解析结果（F4 尚未实现）。
-- 万一有 'pymupdf' 的旧行，新约束校验会直接失败、整批回滚（约束校验不受行级安全影响，会检查每一行），不会静默漏改。

-- migrate:up

ALTER TABLE app.document_pages DROP CONSTRAINT document_pages_parse_route_check;
ALTER TABLE app.document_pages ADD CONSTRAINT document_pages_parse_route_check
  CHECK (parse_route IN ('native', 'vlm'));   -- 还没分配路线时为空
COMMENT ON COLUMN app.document_pages.parse_route IS
  '解析路线：native = 原生文字层（v1.10 起用 pypdfium2），vlm = 视觉大模型；还没分配时为空';
COMMENT ON COLUMN app.document_pages.bbox_index_json IS
  '文字坐标，只有 native 页有；结标清理时置空';

-- migrate:down

ALTER TABLE app.document_pages DROP CONSTRAINT document_pages_parse_route_check;
ALTER TABLE app.document_pages ADD CONSTRAINT document_pages_parse_route_check
  CHECK (parse_route IN ('pymupdf', 'vlm'));
COMMENT ON COLUMN app.document_pages.parse_route IS NULL;
COMMENT ON COLUMN app.document_pages.bbox_index_json IS NULL;
