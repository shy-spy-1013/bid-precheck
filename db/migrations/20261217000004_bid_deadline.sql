-- 第 3 批补充：截标时间
-- 为项目表增加截标时间字段，并放宽相应变更约束。
--   1. projects 加 bid_deadline（截标时间）；
--   2. 招标变更的每条变更分两类：要点类必须带 lineage_id；项目信息类（截标时间、限价等）写明改的是哪个字段，不要求 lineage_id。

-- migrate:up

ALTER TABLE app.projects ADD COLUMN bid_deadline timestamptz;  -- 截标时间；招标变更推迟时由人工确认后更新
COMMENT ON COLUMN app.projects.bid_deadline IS '截标时间（含时区）；首页按它排序';

GRANT UPDATE (bid_deadline) ON app.projects TO app_web;

-- 每条变更必须是对象：
--   kind 不写或写 checkpoint：要点类，必须带合法的 lineage_id（小写 UUID）
--   kind = project_info：项目信息类，必须写明 field（改的是哪个字段），不要求 lineage_id
--   其他 kind 一律不认
CREATE OR REPLACE FUNCTION app.diff_items_valid(items jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE
AS $$
  SELECT items IS NULL
      OR (jsonb_typeof(items) = 'array'
          AND NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(items) e
             WHERE jsonb_typeof(e) <> 'object'
                OR CASE COALESCE(e ->> 'kind', 'checkpoint')
                     WHEN 'checkpoint'   THEN COALESCE(e ->> 'lineage_id', '') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                     WHEN 'project_info' THEN COALESCE(btrim(e ->> 'field'), '') = ''
                     ELSE true
                   END))
$$;

-- migrate:down

CREATE OR REPLACE FUNCTION app.diff_items_valid(items jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE
AS $$
  SELECT items IS NULL
      OR (jsonb_typeof(items) = 'array'
          AND NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(items) e
             WHERE jsonb_typeof(e) <> 'object'
                OR NOT (e ->> 'lineage_id' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
                OR e ->> 'lineage_id' IS NULL))
$$;

REVOKE UPDATE (bid_deadline) ON app.projects FROM app_web;
ALTER TABLE app.projects DROP COLUMN bid_deadline;
