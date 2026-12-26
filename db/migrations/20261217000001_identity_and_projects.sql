-- 第 1 批：租户、用户、项目、项目成员 + 租户隔离（RLS）的通用写法
-- 依据：Schema v1.8 第二节第 1–4 条、第三节 A（身份 3 表）与 B.1（projects）。
-- 由 app_owner 执行（dbmate 自动包在一个事务里，任何一句失败整批回滚）。

-- migrate:up

-- ============================================================
-- 0. 当前租户：每个事务开头由后端执行 SET LOCAL app.tenant_id = '...'
--    没设（或事务结束后自动清空成空字符串）时返回 NULL。
--    策略里写 tenant_id = NULL 永远不成立 → 读到 0 行、写入被拒（失败关闭）。
-- ============================================================
CREATE FUNCTION app.current_tenant_id() RETURNS uuid
LANGUAGE sql STABLE
AS $$ SELECT NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid $$;

COMMENT ON FUNCTION app.current_tenant_id() IS
  '当前事务的租户 ID；未设置时为 NULL，所有租户隔离策略因此失败关闭';

-- ============================================================
-- 1. tenants：企业租户
--    新租户由平台运营用超级用户开通，业务账号只能读自己这一行。
-- ============================================================
CREATE TABLE app.tenants (
  id                  uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  name                text        NOT NULL CHECK (btrim(name) <> ''),
  status              text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  allow_eval_feedback boolean     NOT NULL DEFAULT false,  -- 是否授权把本租户数据用于评测改进，默认不授权
  created_at          timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE app.tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.tenants FORCE ROW LEVEL SECURITY;   -- 表所有者 app_owner 也受策略约束
CREATE POLICY tenant_isolation ON app.tenants FOR ALL TO app_web, app_worker
  USING (id = app.current_tenant_id())
  WITH CHECK (id = app.current_tenant_id());

-- ============================================================
-- 2. users：租户内用户（所有 created_by / operator_id 的外键目标）
-- ============================================================
CREATE TABLE app.users (
  id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid        NOT NULL REFERENCES app.tenants (id),
  email        text,
  phone        text,
  display_name text        NOT NULL CHECK (btrim(display_name) <> ''),
  department   text,
  status       text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  CHECK (email IS NOT NULL OR phone IS NOT NULL),     -- 至少要有一种登录方式
  UNIQUE (tenant_id, email),
  UNIQUE (tenant_id, id)                              -- 供其他表做复合外键 (tenant_id, user_id)
);

ALTER TABLE app.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.users FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.users FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- ============================================================
-- 3. projects：投标项目
-- ============================================================
CREATE TABLE app.projects (
  id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid        NOT NULL REFERENCES app.tenants (id),
  name         text        NOT NULL CHECK (btrim(name) <> ''),
  created_by   uuid        NOT NULL,
  outline_json jsonb,                                  -- 阶段 1 生成的投标文件章节大纲
  is_drill     boolean     NOT NULL DEFAULT false,     -- 演练项目；建好后不可改（见下方触发器）
  purged_at    timestamptz,                            -- 结标清理时间
  created_at   timestamptz NOT NULL DEFAULT now(),
  -- 复合外键：创建人必须是同一租户的用户，跨租户关联在数据库底层就插不进去
  FOREIGN KEY (tenant_id, created_by) REFERENCES app.users (tenant_id, id),
  UNIQUE (tenant_id, id),                              -- 供子表做复合外键 (tenant_id, project_id)
  UNIQUE (tenant_id, id, is_drill)                     -- 供要点、检查任务绑定「演练 / 正式」一致
);

ALTER TABLE app.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.projects FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.projects FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 建项后 is_drill 不可变：演练转正式必须新建项目。连超级用户直接改也会被拒。
CREATE FUNCTION app.forbid_is_drill_change() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF NEW.is_drill IS DISTINCT FROM OLD.is_drill THEN
    RAISE EXCEPTION '项目建好后不能修改 is_drill（演练转正式请新建项目）：project_id=%', OLD.id;
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER projects_is_drill_immutable
  BEFORE UPDATE ON app.projects
  FOR EACH ROW EXECUTE FUNCTION app.forbid_is_drill_change();

-- ============================================================
-- 4. project_members：项目成员与角色
--    项目级权限（谁能看哪个项目、技术/商务能做什么）由应用层鉴权，不写进 RLS（Schema 第二节第 4 条）。
--    RLS 只守租户边界。
-- ============================================================
CREATE TABLE app.project_members (
  tenant_id  uuid        NOT NULL,
  project_id uuid        NOT NULL,
  user_id    uuid        NOT NULL,
  role       text        NOT NULL CHECK (role IN ('tech', 'commercial', 'admin')),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, project_id, user_id),
  FOREIGN KEY (tenant_id, project_id) REFERENCES app.projects (tenant_id, id),
  FOREIGN KEY (tenant_id, user_id)    REFERENCES app.users (tenant_id, id)
);

ALTER TABLE app.project_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.project_members FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.project_members FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- ============================================================
-- 5. 表权限：只给用得到的动作；能改的列逐列列出
--    没列出的列（如 tenant_id、created_by、is_drill）业务账号改不了。
-- ============================================================
GRANT SELECT ON app.tenants TO app_web, app_worker;

GRANT SELECT, INSERT ON app.users TO app_web;
GRANT UPDATE (email, phone, display_name, department, status) ON app.users TO app_web;

GRANT SELECT, INSERT ON app.projects TO app_web;
GRANT UPDATE (name, outline_json, purged_at) ON app.projects TO app_web;
GRANT SELECT ON app.projects TO app_worker;

GRANT SELECT, INSERT, DELETE ON app.project_members TO app_web;
GRANT UPDATE (role) ON app.project_members TO app_web;

-- migrate:down

DROP TABLE app.project_members;
DROP TABLE app.projects;
DROP FUNCTION app.forbid_is_drill_change();
DROP TABLE app.users;
DROP TABLE app.tenants;
DROP FUNCTION app.current_tenant_id();
