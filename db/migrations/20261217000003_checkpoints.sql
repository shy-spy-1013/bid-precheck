-- 第 3 批：要点表版本、招标变更提案、要点、分包限价 + 冻结后禁改
-- 要点的 lineage_id 不可变。
-- 租户隔离沿用第 1 批写法。

-- migrate:up

-- ============================================================
-- 0. 报价修正规则默认值：财政部 87 号令第五十九条（四项原序）
--    只用于在界面上说明「评标时通常以哪个为准」，不参与是否超过最高限价的判定。
-- ============================================================
CREATE FUNCTION app.default_quote_correction_rules() RETURNS jsonb
LANGUAGE sql IMMUTABLE
AS $$ SELECT jsonb_build_object(
  'source',  '财政部令第 87 号《政府采购货物和服务招标投标管理办法》第五十九条',
  'purpose', 'display_only',
  'rules', jsonb_build_array(
    jsonb_build_object('order', 1, 'text', '投标文件中开标一览表（报价表）内容与投标文件中相应内容不一致的，以开标一览表（报价表）为准'),
    jsonb_build_object('order', 2, 'text', '大写金额和小写金额不一致的，以大写金额为准'),
    jsonb_build_object('order', 3, 'text', '单价金额小数点或者百分比有明显错位的，以开标一览表的总价为准，并修改单价'),
    jsonb_build_object('order', 4, 'text', '总价金额与按单价汇总金额不一致的，以单价金额计算结果为准')),
  'multi_conflict', '同时出现两种以上不一致的，按照前款规定的顺序修正',
  'confirmation',   '修正后的报价经投标人确认后产生约束力，投标人不确认的，其投标无效') $$;

-- 用 64 位整数做「咨询锁」的钥匙：锁定要点表和改要点会互相等待（见下方触发器）
CREATE FUNCTION app.lock_key(kind text, id uuid) RETURNS bigint
LANGUAGE sql IMMUTABLE
AS $$ SELECT hashtextextended(kind || ':' || id::text, 0) $$;

-- ============================================================
-- 1. checkpoint_sets：要点表的一个版本
--    draft（草稿，可改）→ locked（人工锁定）或 frozen_unlocked（未锁定就发起了检查，自动冻结）
--    locked / frozen_unlocked → superseded（被新版本取代）。后三种状态整行不可改、不可删。
-- ============================================================
CREATE TABLE app.checkpoint_sets (
  id                          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                   uuid        NOT NULL,
  project_id                  uuid        NOT NULL,
  version_no                  integer     NOT NULL,   -- 第几版，由下方触发器分配
  source_batch_id             uuid,                   -- 来自哪个招标文件 / 招标变更批次；只有演练项目可以为空
  status                      text        NOT NULL DEFAULT 'draft'
                                          CHECK (status IN ('draft', 'frozen_unlocked', 'locked', 'superseded')),
  quote_correction_rules_json jsonb       NOT NULL DEFAULT app.default_quote_correction_rules()
                                          CHECK (jsonb_typeof(quote_correction_rules_json -> 'rules') = 'array'),
  locked_by                   uuid,
  locked_at                   timestamptz,
  lock_version                integer     NOT NULL DEFAULT 1,  -- 草稿编辑的乐观锁版本号
  created_at                  timestamptz NOT NULL DEFAULT now(),
  CHECK (status <> 'locked' OR (locked_by IS NOT NULL AND locked_at IS NOT NULL)),  -- 锁定必须记下是谁、什么时候
  FOREIGN KEY (tenant_id, project_id)                  REFERENCES app.projects (tenant_id, id),
  FOREIGN KEY (tenant_id, project_id, source_batch_id) REFERENCES app.document_batches (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, locked_by)                   REFERENCES app.users (tenant_id, id),
  UNIQUE (tenant_id, project_id, version_no),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, project_id, id)
);

-- Schema 原文：每个项目同一时刻最多 1 个 locked 版本
CREATE UNIQUE INDEX checkpoint_sets_one_locked
  ON app.checkpoint_sets (tenant_id, project_id) WHERE status = 'locked';
-- 比 Schema 更严：每个项目同一时刻只有 1 个「当前版本」（草稿、锁定、冻结三者之一），其余都是被取代的旧版
CREATE UNIQUE INDEX checkpoint_sets_one_current
  ON app.checkpoint_sets (tenant_id, project_id) WHERE status <> 'superseded';

ALTER TABLE app.checkpoint_sets ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.checkpoint_sets FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.checkpoint_sets FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 新建版本：只能是草稿；来源批次必须是已封存的招标文件或招标变更（演练项目可以没有）；版本号自动 +1
CREATE FUNCTION app.checkpoint_sets_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  b_type   text;
  b_status text;
  drill    boolean;
BEGIN
  IF NEW.status <> 'draft' THEN
    RAISE EXCEPTION '新建的要点表版本只能是草稿（draft），实际为 %', NEW.status;
  END IF;

  IF NEW.source_batch_id IS NULL THEN
    SELECT is_drill INTO drill FROM app.projects WHERE tenant_id = NEW.tenant_id AND id = NEW.project_id;
    IF drill IS NOT TRUE THEN
      RAISE EXCEPTION '正式项目的要点表必须注明来自哪个招标文件或招标变更批次：project_id=%', NEW.project_id;
    END IF;
  ELSE
    SELECT batch_type, status INTO b_type, b_status
      FROM app.document_batches WHERE tenant_id = NEW.tenant_id AND id = NEW.source_batch_id;
    IF b_type IS NULL OR b_type NOT IN ('tender_init', 'addendum') OR b_status <> 'sealed' THEN
      RAISE EXCEPTION '要点表只能来自已封存的招标文件或招标变更批次（这个批次是 % / %）', b_type, b_status;
    END IF;
  END IF;

  -- 同一项目串行取版本号（咨询锁不需要额外表权限，Worker 和 Web 都能用）
  PERFORM pg_advisory_xact_lock(app.lock_key('checkpoint_sets.version', NEW.project_id));
  SELECT COALESCE(max(version_no), 0) + 1 INTO NEW.version_no
    FROM app.checkpoint_sets WHERE tenant_id = NEW.tenant_id AND project_id = NEW.project_id;

  RETURN NEW;
END
$$;

CREATE TRIGGER checkpoint_sets_before_insert
  BEFORE INSERT ON app.checkpoint_sets
  FOR EACH ROW EXECUTE FUNCTION app.checkpoint_sets_before_insert();

-- 修改版本：
--   草稿：可以改修正规则、乐观锁版本号、状态；锁定前要求所有有效要点都已人工确认，且至少 1 条
--   锁定 / 冻结：只允许整行不变地转为 superseded
--   被取代：什么都不能改
CREATE FUNCTION app.checkpoint_sets_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  -- 独占咨询锁：和「改要点 / 改限价」互相等待，防止一边锁定一边又改了要点
  PERFORM pg_advisory_xact_lock(app.lock_key('checkpoint_sets.content', OLD.id));

  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.version_no, NEW.source_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.version_no, OLD.source_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '要点表版本的项目、版本号、来源批次不能修改：checkpoint_set_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('locked', 'frozen_unlocked') THEN
    IF NEW.status <> 'superseded'
       OR (NEW.quote_correction_rules_json, NEW.locked_by, NEW.locked_at, NEW.lock_version)
          IS DISTINCT FROM (OLD.quote_correction_rules_json, OLD.locked_by, OLD.locked_at, OLD.lock_version) THEN
      RAISE EXCEPTION '要点表第 % 版已经是 % 状态，只能整体转为 superseded（被新版本取代），不能修改内容', OLD.version_no, OLD.status;
    END IF;
  ELSIF OLD.status = 'superseded' THEN
    RAISE EXCEPTION '要点表第 % 版已被新版本取代，不能再修改', OLD.version_no;
  ELSIF NEW.status = 'locked' THEN
    -- 草稿 → 锁定
    IF NOT EXISTS (SELECT 1 FROM app.checkpoints
                    WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status <> 'deprecated') THEN
      RAISE EXCEPTION '要点表第 % 版没有任何有效要点，不能锁定', OLD.version_no;
    END IF;
    IF EXISTS (SELECT 1 FROM app.checkpoints
                WHERE tenant_id = OLD.tenant_id AND checkpoint_set_id = OLD.id AND status = 'pending') THEN
      RAISE EXCEPTION '要点表第 % 版还有未确认的要点，不能锁定', OLD.version_no;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER checkpoint_sets_before_update
  BEFORE UPDATE ON app.checkpoint_sets
  FOR EACH ROW EXECUTE FUNCTION app.checkpoint_sets_before_update();

-- 只有草稿可以删除；锁定、冻结、被取代的版本永远保留
CREATE FUNCTION app.checkpoint_sets_before_delete() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF OLD.status <> 'draft' THEN
    RAISE EXCEPTION '要点表第 % 版已经是 % 状态，不能删除', OLD.version_no, OLD.status;
  END IF;
  RETURN OLD;
END
$$;

CREATE TRIGGER checkpoint_sets_before_delete
  BEFORE DELETE ON app.checkpoint_sets
  FOR EACH ROW EXECUTE FUNCTION app.checkpoint_sets_before_delete();

-- ============================================================
-- 2. addendum_proposals：招标变更提案（暂存「系统读出来的变更」，等人逐条核对）
--    parsing（解析中）→ pending_confirm（待确认）→ applied（已生效）或 rejected（已驳回）
-- ============================================================
CREATE TABLE app.addendum_proposals (
  id                     uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id              uuid        NOT NULL,
  project_id             uuid        NOT NULL,
  base_checkpoint_set_id uuid        NOT NULL,   -- 在哪个版本基础上变更
  addendum_batch_id      uuid        NOT NULL,   -- 招标变更文件所在批次
  status                 text        NOT NULL DEFAULT 'parsing'
                                     CHECK (status IN ('parsing', 'pending_confirm', 'applied', 'rejected')),
  diff_items_json        jsonb,      -- 逐条变更；每条必须带 lineage_id（结标清理时置空）
  confirmed_by           uuid,
  confirmed_at           timestamptz,
  created_at             timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, project_id, base_checkpoint_set_id) REFERENCES app.checkpoint_sets (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, project_id, addendum_batch_id)      REFERENCES app.document_batches (tenant_id, project_id, id),
  FOREIGN KEY (tenant_id, confirmed_by)                       REFERENCES app.users (tenant_id, id),
  UNIQUE (tenant_id, id),
  CHECK (status <> 'applied' OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)),
  -- 待确认时必须已经有变更内容（解析中可以还没有；生效、驳回后结标清理会置空）
  CHECK (status <> 'pending_confirm' OR diff_items_json IS NOT NULL)
);

-- 同一份招标变更同一时刻只能有 1 个没被驳回的提案
CREATE UNIQUE INDEX addendum_proposals_one_open_per_batch
  ON app.addendum_proposals (tenant_id, addendum_batch_id) WHERE status <> 'rejected';

ALTER TABLE app.addendum_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.addendum_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.addendum_proposals FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 变更内容必须是数组，每条都是对象，且带合法的 lineage_id（要点的终身编号）
CREATE FUNCTION app.diff_items_valid(items jsonb) RETURNS boolean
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

ALTER TABLE app.addendum_proposals
  ADD CONSTRAINT addendum_proposals_diff_items_have_lineage CHECK (app.diff_items_valid(diff_items_json));

CREATE FUNCTION app.addendum_proposals_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  b_type   text;
  b_status text;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'parsing' THEN
      RAISE EXCEPTION '新建的招标变更提案只能是 parsing（解析中），实际为 %', NEW.status;
    END IF;
    SELECT batch_type, status INTO b_type, b_status
      FROM app.document_batches WHERE tenant_id = NEW.tenant_id AND id = NEW.addendum_batch_id;
    IF b_type IS DISTINCT FROM 'addendum' OR b_status IS DISTINCT FROM 'sealed' THEN
      RAISE EXCEPTION '招标变更提案只能来自已封存的招标变更批次（这个批次是 % / %）', b_type, b_status;
    END IF;
    RETURN NEW;
  END IF;

  -- UPDATE
  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.base_checkpoint_set_id, NEW.addendum_batch_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.base_checkpoint_set_id, OLD.addendum_batch_id, OLD.created_at) THEN
    RAISE EXCEPTION '招标变更提案的项目、基础版本、来源批次不能修改：proposal_id=%', OLD.id;
  END IF;

  IF OLD.status IN ('applied', 'rejected') THEN
    -- 已生效 / 已驳回：只允许结标清理把变更内容置空
    IF NEW.diff_items_json IS NOT NULL
       OR (NEW.status, NEW.confirmed_by, NEW.confirmed_at) IS DISTINCT FROM (OLD.status, OLD.confirmed_by, OLD.confirmed_at) THEN
      RAISE EXCEPTION '招标变更提案已经是 % 状态，只能在结标清理时清空变更内容', OLD.status;
    END IF;
  ELSIF NOT ((OLD.status = 'parsing'         AND NEW.status IN ('parsing', 'pending_confirm', 'rejected'))
          OR (OLD.status = 'pending_confirm' AND NEW.status IN ('pending_confirm', 'applied', 'rejected'))) THEN
    RAISE EXCEPTION '招标变更提案不能从 % 变成 %', OLD.status, NEW.status;
  END IF;

  RETURN NEW;
END
$$;

CREATE TRIGGER addendum_proposals_guard
  BEFORE INSERT OR UPDATE ON app.addendum_proposals
  FOR EACH ROW EXECUTE FUNCTION app.addendum_proposals_guard();

-- ============================================================
-- 3. checkpoints：要点（一个版本里的一条）
--    lineage_id 是要点的「终身编号」：第一次创建时分配，之后每个新版本原样沿用，永远不能改。
--    code（如 CP-001）只给界面显示用。
-- ============================================================
CREATE TABLE app.checkpoints (
  id                uuid    PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid    NOT NULL,
  project_id        uuid    NOT NULL,
  checkpoint_set_id uuid    NOT NULL,
  lineage_id        uuid    NOT NULL,
  code              text    NOT NULL CHECK (btrim(code) <> ''),
  category          text    NOT NULL CHECK (btrim(category) <> ''),
  severity          text    NOT NULL CHECK (severity IN ('red', 'yellow', 'commercial', 'format')),
  summary           text    NOT NULL CHECK (btrim(summary) <> ''),
  content_hash      text    NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),  -- 继承比对用的内容指纹，由应用层算
  is_drill          boolean NOT NULL,
  source_refs_json  jsonb   NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(source_refs_json) = 'array'),
  status            text    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'locked', 'deprecated')),
  version           integer NOT NULL DEFAULT 1,  -- 草稿编辑的乐观锁版本号，不参与继承比对
  FOREIGN KEY (tenant_id, project_id, checkpoint_set_id) REFERENCES app.checkpoint_sets (tenant_id, project_id, id),
  -- 要点的「演练 / 正式」必须和项目一致
  FOREIGN KEY (tenant_id, project_id, is_drill)          REFERENCES app.projects (tenant_id, id, is_drill),
  -- 正式项目的要点必须注明招标原文出处
  CHECK (is_drill OR jsonb_array_length(source_refs_json) > 0),
  UNIQUE (tenant_id, checkpoint_set_id, code),
  UNIQUE (tenant_id, checkpoint_set_id, lineage_id),
  UNIQUE (tenant_id, id)
);

CREATE INDEX checkpoints_lineage_idx ON app.checkpoints (tenant_id, lineage_id);  -- 跨版本按终身编号查

ALTER TABLE app.checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.checkpoints FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.checkpoints FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- ============================================================
-- 4. tender_lot_limits：分包限价（预算、最高限价、异常低价线）
-- ============================================================
CREATE TABLE app.tender_lot_limits (
  id                 uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id          uuid          NOT NULL,
  checkpoint_set_id  uuid          NOT NULL,
  lot_code           text          NOT NULL DEFAULT 'DEFAULT' CHECK (btrim(lot_code) <> ''),  -- 单包项目用 DEFAULT
  budget_amount      numeric(18,2) CHECK (budget_amount > 0),
  max_ceiling_price  numeric(18,2) CHECK (max_ceiling_price > 0),
  min_abnormal_price numeric(18,2) CHECK (min_abnormal_price > 0),
  source_doc_id      uuid,         -- 演练项目没有招标文件，可以为空
  source_page        integer       CHECK (source_page > 0),
  FOREIGN KEY (tenant_id, checkpoint_set_id) REFERENCES app.checkpoint_sets (tenant_id, id),
  FOREIGN KEY (tenant_id, source_doc_id)     REFERENCES app.documents (tenant_id, id),
  UNIQUE (tenant_id, checkpoint_set_id, lot_code),
  CHECK (budget_amount IS NOT NULL OR max_ceiling_price IS NOT NULL),          -- 至少要有预算或最高限价之一
  CHECK (min_abnormal_price IS NULL OR max_ceiling_price IS NULL OR min_abnormal_price < max_ceiling_price),
  CHECK ((source_doc_id IS NULL) = (source_page IS NULL))                      -- 出处的文件和页码要么都有，要么都没有
);

ALTER TABLE app.tender_lot_limits ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.tender_lot_limits FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.tender_lot_limits FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- ============================================================
-- 5. 冻结后禁改：要点和限价只能在所属版本是「草稿」时增删改（N5 + P0-c）
--    共享咨询锁：多个人可以同时改草稿；但和「锁定 / 冻结」互相等待。
-- ============================================================
CREATE FUNCTION app.require_draft_checkpoint_set() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  set_id  uuid;
  ten_id  uuid;
  st      text;
  ver     integer;
BEGIN
  IF TG_OP = 'DELETE' THEN set_id := OLD.checkpoint_set_id; ten_id := OLD.tenant_id;
  ELSE                     set_id := NEW.checkpoint_set_id; ten_id := NEW.tenant_id; END IF;

  IF TG_OP = 'UPDATE' THEN
    IF NEW.checkpoint_set_id IS DISTINCT FROM OLD.checkpoint_set_id OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
      RAISE EXCEPTION '% 不能挪到别的要点表版本：id=%', TG_TABLE_NAME, OLD.id;
    END IF;
    -- 要点的终身编号、所属项目、演练标记永远不能改（决策 4 + N5）
    IF TG_TABLE_NAME = 'checkpoints'
       AND (to_jsonb(NEW) -> 'lineage_id', to_jsonb(NEW) -> 'project_id', to_jsonb(NEW) -> 'is_drill')
           IS DISTINCT FROM (to_jsonb(OLD) -> 'lineage_id', to_jsonb(OLD) -> 'project_id', to_jsonb(OLD) -> 'is_drill') THEN
      RAISE EXCEPTION '要点的 lineage_id（终身编号）、所属项目、演练标记不能修改：checkpoint_id=%', OLD.id;
    END IF;
  END IF;

  PERFORM pg_advisory_xact_lock_shared(app.lock_key('checkpoint_sets.content', set_id));
  SELECT status, version_no INTO st, ver FROM app.checkpoint_sets WHERE tenant_id = ten_id AND id = set_id;

  IF st IS NULL THEN
    RAISE EXCEPTION '找不到这个要点表版本（不存在，或不属于当前租户）：checkpoint_set_id=%', set_id;
  ELSIF st <> 'draft' THEN
    RAISE EXCEPTION '要点表第 % 版已经是 % 状态，里面的要点和限价不能再增删改（要改请复制为新版本）', ver, st;
  END IF;

  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END
$$;

CREATE TRIGGER checkpoints_require_draft
  BEFORE INSERT OR UPDATE OR DELETE ON app.checkpoints
  FOR EACH ROW EXECUTE FUNCTION app.require_draft_checkpoint_set();

CREATE TRIGGER tender_lot_limits_require_draft
  BEFORE INSERT OR UPDATE OR DELETE ON app.tender_lot_limits
  FOR EACH ROW EXECUTE FUNCTION app.require_draft_checkpoint_set();

-- ============================================================
-- 6. 表权限
--    Worker：阶段 1 自动拆解时建草稿版本、写要点和限价；解析招标变更、写提案内容；结标清理时清空提案内容
--    Web：人工核对、编辑草稿、锁定、复制为新版本、确认或驳回招标变更
--    「未锁定就发起检查 → 自动冻结」由第 4 批的发起检查流程完成
-- ============================================================
GRANT SELECT, INSERT ON app.checkpoint_sets TO app_web, app_worker;
GRANT UPDATE (status, quote_correction_rules_json, locked_by, locked_at, lock_version) ON app.checkpoint_sets TO app_web;

GRANT SELECT, INSERT ON app.addendum_proposals TO app_web, app_worker;
GRANT UPDATE (status, confirmed_by, confirmed_at, diff_items_json) ON app.addendum_proposals TO app_web;
GRANT UPDATE (status, diff_items_json) ON app.addendum_proposals TO app_worker;

GRANT SELECT, INSERT ON app.checkpoints TO app_web, app_worker;
GRANT UPDATE (code, category, severity, summary, content_hash, source_refs_json, status, version) ON app.checkpoints TO app_web;
GRANT DELETE ON app.checkpoints TO app_web;

GRANT SELECT, INSERT ON app.tender_lot_limits TO app_web, app_worker;
GRANT UPDATE (lot_code, budget_amount, max_ceiling_price, min_abnormal_price, source_doc_id, source_page)
  ON app.tender_lot_limits TO app_web;
GRANT DELETE ON app.tender_lot_limits TO app_web;

-- migrate:down

DROP TABLE app.tender_lot_limits;
DROP TABLE app.checkpoints;
DROP FUNCTION app.require_draft_checkpoint_set();
DROP TABLE app.addendum_proposals;
DROP FUNCTION app.addendum_proposals_guard();
DROP FUNCTION app.diff_items_valid(jsonb);
DROP TABLE app.checkpoint_sets;
DROP FUNCTION app.checkpoint_sets_before_delete();
DROP FUNCTION app.checkpoint_sets_before_update();
DROP FUNCTION app.checkpoint_sets_before_insert();
DROP FUNCTION app.lock_key(text, uuid);
DROP FUNCTION app.default_quote_correction_rules();
