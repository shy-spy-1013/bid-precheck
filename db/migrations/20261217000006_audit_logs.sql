-- 第 5 批：操作记录（Schema v1.8 §11）
--   audit_logs          主表：只追加，永不修改、永不删除（谁、何时、对什么、做了什么、理由、内容指纹）
--   audit_log_payloads  副表：改动前后的具体内容（敏感），结标清理时物理删除；主表留着，指纹还能对上
-- 规则：
--   · 业务账号只有「查」和「新增」，没有改、删、清空；连表所有者和超级用户改、删也会被触发器拒绝
--   · 演练项目不写操作记录（PRD：演练结果不进入正式留痕）
--   · 写入顺序：先主表、后副表；副表内容的指纹必须和主表记下的一致
--   · 副表只能在项目已标记结标清理（projects.purged_at 有值）后，由 Worker 删除

-- migrate:up

-- 内容指纹：对 jsonb 的标准文本取 SHA-256。
-- 应用写主表时在同一条 SQL 里调用它：INSERT ... payload_sha256 = app.payload_sha256($1::jsonb)，副表再插同一个 $1
CREATE FUNCTION app.payload_sha256(payload jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$ SELECT encode(sha256(convert_to(payload::text, 'UTF8')), 'hex') $$;

CREATE TABLE app.audit_logs (
  id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid        NOT NULL REFERENCES app.tenants (id),
  project_id      uuid,                                   -- 只有针对账号本身的操作（target_type = 'user'）为空
  target_type     text        NOT NULL CHECK (target_type IN (
                    'project', 'project_member', 'document_batch', 'document', 'checkpoint_set', 'checkpoint',
                    'tender_lot_limit', 'addendum_proposal', 'review_run', 'review_finding', 'user')),
  target_id       uuid        NOT NULL,
  action          text        NOT NULL CHECK (action IN (
                    'upload', 'delete', 'lock', 'edit', 'addendum_sync', 'human_approve', 'override',
                    'inherit', 'cancel', 'role_change', 'data_purge')),
  operator_id     uuid,                                   -- 为空 = 系统自动（只允许继承、结标清理）
  reason          text,
  payload_sha256  text        CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),   -- 没有副表内容时为空
  prev_hash       text        CHECK (prev_hash ~ '^[0-9a-f]{64}$'),        -- 二期哈希链预留
  row_hash        text        CHECK (row_hash ~ '^[0-9a-f]{64}$'),         -- 二期哈希链预留
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, project_id)  REFERENCES app.projects (tenant_id, id),
  FOREIGN KEY (tenant_id, operator_id) REFERENCES app.users (tenant_id, id),
  CHECK ((target_type = 'user') = (project_id IS NULL)),
  CHECK (operator_id IS NOT NULL OR action IN ('inherit', 'data_purge')),
  CHECK (action NOT IN ('human_approve', 'override') OR btrim(COALESCE(reason, '')) <> ''),   -- 人工放行、判误报必须写理由
  -- 专用动作只能落在对应的对象上
  CHECK (action NOT IN ('human_approve', 'override', 'inherit') OR target_type = 'review_finding'),
  CHECK (action <> 'lock'          OR target_type = 'checkpoint_set'),
  CHECK (action <> 'cancel'        OR target_type = 'review_run'),
  CHECK (action <> 'role_change'   OR target_type = 'project_member'),
  CHECK (action <> 'data_purge'    OR target_type = 'project'),
  CHECK (action <> 'addendum_sync' OR target_type = 'addendum_proposal')
);
CREATE INDEX audit_logs_project_idx ON app.audit_logs (tenant_id, project_id, created_at);
CREATE INDEX audit_logs_target_idx  ON app.audit_logs (tenant_id, target_type, target_id);
COMMENT ON TABLE app.audit_logs IS '操作记录主表：只追加，永不修改、永不删除；演练项目不写';

CREATE FUNCTION app.audit_logs_before_insert() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  drill boolean;
BEGIN
  NEW.created_at := now();                               -- 时间由数据库定，不能补记、倒填
  IF NEW.project_id IS NOT NULL THEN
    SELECT p.is_drill INTO drill FROM app.projects p WHERE p.tenant_id = NEW.tenant_id AND p.id = NEW.project_id;
    IF NOT FOUND THEN
      RAISE EXCEPTION '找不到这个项目：project_id=%', NEW.project_id;
    END IF;
    IF drill THEN
      RAISE EXCEPTION '演练项目不写操作记录：project_id=%', NEW.project_id;
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER audit_logs_before_insert BEFORE INSERT ON app.audit_logs
  FOR EACH ROW EXECUTE FUNCTION app.audit_logs_before_insert();

-- 主表改、删、清空：谁来都拒（包括表所有者和超级用户；只有关掉触发器才能绕过，那本身就是越权）
CREATE FUNCTION app.audit_logs_forbid_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  RAISE EXCEPTION '操作记录只能新增，不能修改、删除或清空（%）', TG_OP;
END $$;
CREATE TRIGGER audit_logs_forbid_update_delete BEFORE UPDATE OR DELETE ON app.audit_logs
  FOR EACH ROW EXECUTE FUNCTION app.audit_logs_forbid_change();
CREATE TRIGGER audit_logs_forbid_truncate BEFORE TRUNCATE ON app.audit_logs
  FOR EACH STATEMENT EXECUTE FUNCTION app.audit_logs_forbid_change();

CREATE TABLE app.audit_log_payloads (
  id                uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid        NOT NULL REFERENCES app.tenants (id),
  project_id        uuid,                                 -- 必须和主表一致（触发器检查）
  audit_log_id      uuid        NOT NULL UNIQUE,          -- 一条主记录最多一份副表内容
  before_after_json jsonb       NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, audit_log_id) REFERENCES app.audit_logs (tenant_id, id),   -- 单向：副表指主表
  FOREIGN KEY (tenant_id, project_id)   REFERENCES app.projects (tenant_id, id)
);
COMMENT ON TABLE app.audit_log_payloads IS '操作记录副表：改动前后内容，结标清理时物理删除，主表不受影响';

CREATE FUNCTION app.audit_log_payloads_before_insert() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  main app.audit_logs;
BEGIN
  NEW.created_at := now();
  SELECT * INTO main FROM app.audit_logs a WHERE a.tenant_id = NEW.tenant_id AND a.id = NEW.audit_log_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION '找不到对应的操作记录（要先写主表，再写副表）：audit_log_id=%', NEW.audit_log_id;
  END IF;
  IF NEW.project_id IS DISTINCT FROM main.project_id THEN
    RAISE EXCEPTION '副表的项目和主表对不上：audit_log_id=%', NEW.audit_log_id;
  END IF;
  IF main.payload_sha256 IS NULL THEN
    RAISE EXCEPTION '主表没有记内容指纹，不能挂副表内容：audit_log_id=%', NEW.audit_log_id;
  END IF;
  IF app.payload_sha256(NEW.before_after_json) <> main.payload_sha256 THEN
    RAISE EXCEPTION '副表内容和主表记下的指纹对不上：audit_log_id=%', NEW.audit_log_id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER audit_log_payloads_before_insert BEFORE INSERT ON app.audit_log_payloads
  FOR EACH ROW EXECUTE FUNCTION app.audit_log_payloads_before_insert();

CREATE FUNCTION app.audit_log_payloads_before_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF NOT EXISTS (SELECT 1 FROM app.projects p
                    WHERE p.tenant_id = OLD.tenant_id AND p.id = OLD.project_id AND p.purged_at IS NOT NULL) THEN
      RAISE EXCEPTION '项目还没标记结标清理，不能删除操作记录的副表内容：audit_log_id=%', OLD.audit_log_id;
    END IF;
    RETURN OLD;
  END IF;
  RAISE EXCEPTION '操作记录的副表内容不能修改或清空（%），只能在结标清理时逐行删除', TG_OP;
END $$;
CREATE TRIGGER audit_log_payloads_before_update_delete BEFORE UPDATE OR DELETE ON app.audit_log_payloads
  FOR EACH ROW EXECUTE FUNCTION app.audit_log_payloads_before_change();
CREATE TRIGGER audit_log_payloads_forbid_truncate BEFORE TRUNCATE ON app.audit_log_payloads
  FOR EACH STATEMENT EXECUTE FUNCTION app.audit_log_payloads_before_change();

-- 租户隔离
ALTER TABLE app.audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.audit_logs FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.audit_logs FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());
ALTER TABLE app.audit_log_payloads ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.audit_log_payloads FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.audit_log_payloads FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 权限：只查、只增；副表只有 Worker 能删（结标清理）
REVOKE ALL ON app.audit_logs, app.audit_log_payloads FROM app_web, app_worker;
GRANT SELECT, INSERT ON app.audit_logs         TO app_web, app_worker;
GRANT SELECT, INSERT ON app.audit_log_payloads TO app_web, app_worker;
GRANT DELETE         ON app.audit_log_payloads TO app_worker;
REVOKE ALL ON FUNCTION app.payload_sha256(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.payload_sha256(jsonb) TO app_web, app_worker;

-- migrate:down

DROP TABLE app.audit_log_payloads;
DROP FUNCTION app.audit_log_payloads_before_change();
DROP FUNCTION app.audit_log_payloads_before_insert();
DROP TABLE app.audit_logs;
DROP FUNCTION app.audit_logs_forbid_change();
DROP FUNCTION app.audit_logs_before_insert();
DROP FUNCTION app.payload_sha256(jsonb);
