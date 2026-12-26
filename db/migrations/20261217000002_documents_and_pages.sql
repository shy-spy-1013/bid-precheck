-- 第 2 批：上传批次、文件、逐页解析结果、检索切片
-- 依据：Schema v1.8 第三节 B.2–B.4、第二节第 5 条（对象 Key 由服务端按租户/项目前缀生成）、第一节（检索选型）。
-- 租户隔离沿用第 1 批写法：ENABLE + FORCE + 只对 app_web / app_worker 的 USING + WITH CHECK 策略。

-- migrate:up

-- ============================================================
-- 1. document_batches：一次上传 = 一个批次（招标文件 / 招标变更 / 投标文件）
--    状态只能 uploading → sealed（封存）或 uploading → aborted（放弃）；封存、放弃后不能再改。
--    只有封存的批次才能被解析、做变更比对、做交标前检查。
-- ============================================================
CREATE TABLE app.document_batches (
  id                   uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id            uuid        NOT NULL,
  project_id           uuid        NOT NULL,
  batch_type           text        NOT NULL CHECK (batch_type IN ('tender_init', 'addendum', 'bid')),
  batch_no             integer     NOT NULL,   -- 由下方触发器分配，客户端传的值会被覆盖
  status               text        NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading', 'sealed', 'aborted')),
  addendum_seq         integer     CHECK (addendum_seq > 0),  -- 招标变更的第几次（招标方的编号）
  official_issued_date date,                                  -- 招标变更的发文日期
  created_by           uuid        NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  -- 招标变更必须填序号和发文日期；其他批次不许填
  CHECK (CASE WHEN batch_type = 'addendum'
              THEN addendum_seq IS NOT NULL AND official_issued_date IS NOT NULL
              ELSE addendum_seq IS NULL AND official_issued_date IS NULL END),
  FOREIGN KEY (tenant_id, project_id) REFERENCES app.projects (tenant_id, id),
  FOREIGN KEY (tenant_id, created_by) REFERENCES app.users (tenant_id, id),
  UNIQUE (tenant_id, project_id, batch_type, batch_no),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, project_id, id)        -- 供 documents 绑定「文件和批次属于同一个项目」
);

-- 同一项目里，没放弃的招标变更序号不能重复
CREATE UNIQUE INDEX document_batches_addendum_seq_uniq
  ON app.document_batches (tenant_id, project_id, addendum_seq)
  WHERE batch_type = 'addendum' AND status <> 'aborted';

ALTER TABLE app.document_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.document_batches FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.document_batches FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 新建批次：先锁住项目这一行，再取「同项目同类型的最大编号 + 1」。
-- 两个人同时上传时，第二个会等第一个提交后再取号，所以不会撞号。
CREATE FUNCTION app.document_batches_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF NEW.status <> 'uploading' THEN
    RAISE EXCEPTION '新建的上传批次只能是 uploading 状态，实际为 %', NEW.status;
  END IF;

  PERFORM 1 FROM app.projects
   WHERE tenant_id = NEW.tenant_id AND id = NEW.project_id
     FOR UPDATE;

  SELECT COALESCE(max(batch_no), 0) + 1 INTO NEW.batch_no
    FROM app.document_batches
   WHERE tenant_id = NEW.tenant_id AND project_id = NEW.project_id AND batch_type = NEW.batch_type;

  RETURN NEW;
END
$$;

CREATE TRIGGER document_batches_assign_no
  BEFORE INSERT ON app.document_batches
  FOR EACH ROW EXECUTE FUNCTION app.document_batches_before_insert();

-- 修改批次：已封存、已放弃的不能再改；上传中只能改状态和招标变更的序号、日期；
-- 封存时批次里至少要有 1 个文件。
CREATE FUNCTION app.document_batches_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF OLD.status <> 'uploading' THEN
    RAISE EXCEPTION '上传批次已经是 % 状态，不能再修改：batch_id=%', OLD.status, OLD.id;
  END IF;

  IF (NEW.id, NEW.tenant_id, NEW.project_id, NEW.batch_type, NEW.batch_no, NEW.created_by, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.tenant_id, OLD.project_id, OLD.batch_type, OLD.batch_no, OLD.created_by, OLD.created_at) THEN
    RAISE EXCEPTION '上传批次只能修改状态和招标变更的序号、发文日期：batch_id=%', OLD.id;
  END IF;

  IF NEW.status = 'sealed' AND NOT EXISTS (
       SELECT 1 FROM app.documents WHERE tenant_id = NEW.tenant_id AND batch_id = NEW.id) THEN
    RAISE EXCEPTION '空批次不能封存，至少要有 1 个文件：batch_id=%', OLD.id;
  END IF;

  RETURN NEW;
END
$$;

-- ============================================================
-- 2. documents：上传的 PDF 文件（文件本体在对象存储里，这里只存元数据）
-- ============================================================
CREATE TABLE app.documents (
  id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id    uuid        NOT NULL,
  project_id   uuid        NOT NULL,
  batch_id     uuid        NOT NULL,
  file_name    text        NOT NULL CHECK (btrim(file_name) <> ''),
  storage_path text        NOT NULL,   -- 对象存储里的 Key，由服务端生成
  sha256       text        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  page_count   integer     NOT NULL CHECK (page_count > 0),
  uploaded_at  timestamptz NOT NULL DEFAULT now(),
  -- 文件路径必须落在本租户、本项目的目录下（Schema 第二节第 5 条，数据库这一层再兜一次底）
  CHECK (storage_path LIKE 'tenants/' || tenant_id || '/projects/' || project_id || '/%'),
  -- 文件和批次必须属于同一租户、同一项目
  FOREIGN KEY (tenant_id, project_id, batch_id) REFERENCES app.document_batches (tenant_id, project_id, id),
  UNIQUE (tenant_id, storage_path),
  UNIQUE (tenant_id, id),
  UNIQUE (tenant_id, project_id, id)        -- 供 document_chunks 绑定「切片和文件属于同一个项目」
);

CREATE INDEX documents_batch_idx ON app.documents (tenant_id, batch_id);

ALTER TABLE app.documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.documents FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.documents FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 文件只能在批次「上传中」时增删；封存后文件清单就定死了。
-- 用 FOR SHARE 锁住批次行：和「封存」操作互相等待，避免一边封存一边又塞进文件。
CREATE FUNCTION app.documents_only_while_uploading() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE
  r      app.documents%ROWTYPE;
  st     text;
BEGIN
  r := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION '文件记录上传后不能修改，要换文件请删掉重传：document_id=%', OLD.id;
  END IF;

  SELECT status INTO st FROM app.document_batches
   WHERE tenant_id = r.tenant_id AND id = r.batch_id
     FOR SHARE;

  IF st IS NULL THEN
    RAISE EXCEPTION '找不到这个批次（不存在，或不属于当前租户）：batch_id=%', r.batch_id;
  ELSIF st <> 'uploading' THEN
    RAISE EXCEPTION '批次已经是 % 状态，不能再增删文件：batch_id=%', st, r.batch_id;
  END IF;

  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END
$$;

CREATE TRIGGER documents_only_while_uploading
  BEFORE INSERT OR UPDATE OR DELETE ON app.documents
  FOR EACH ROW EXECUTE FUNCTION app.documents_only_while_uploading();

-- documents 建好后才能挂批次的修改触发器（它要查 documents 表）
CREATE TRIGGER document_batches_status_flow
  BEFORE UPDATE ON app.document_batches
  FOR EACH ROW EXECUTE FUNCTION app.document_batches_before_update();

-- ============================================================
-- 3. document_pages：逐页解析结果（坏页 / 解析失败的唯一事实来源）
-- ============================================================
CREATE TABLE app.document_pages (
  id                  uuid    PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id           uuid    NOT NULL,
  document_id         uuid    NOT NULL,
  page_no             integer NOT NULL CHECK (page_no > 0),
  parse_route         text    CHECK (parse_route IN ('pymupdf', 'vlm')),  -- 还没分配路线时为空
  parse_status        text    NOT NULL DEFAULT 'pending'
                              CHECK (parse_status IN ('pending', 'parsing', 'ok', 'fast_fail')),
  extracted_text      text,           -- 结标清理时置空
  page_content_sha256 text    CHECK (page_content_sha256 ~ '^[0-9a-f]{64}$'),  -- 去掉页眉页脚页码后的页面指纹
  bbox_index_json     jsonb,          -- 文字坐标，只有 pymupdf 页有；结标清理时置空
  error_message       text,
  FOREIGN KEY (tenant_id, document_id) REFERENCES app.documents (tenant_id, id),
  UNIQUE (tenant_id, document_id, page_no),
  UNIQUE (tenant_id, id),
  -- 视觉模型解析的页没有可靠坐标
  CHECK (parse_route IS DISTINCT FROM 'vlm' OR bbox_index_json IS NULL),
  -- 解析成功的页必须知道走了哪条路线，并且有页面指纹（继承判定要用）
  CHECK (parse_status <> 'ok' OR (parse_route IS NOT NULL AND page_content_sha256 IS NOT NULL)),
  -- 解析失败的页必须写明原因
  CHECK (parse_status <> 'fast_fail' OR error_message IS NOT NULL)
);

ALTER TABLE app.document_pages ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.document_pages FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.document_pages FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- 只有封存批次里的文件才能开始逐页解析。封存是终态，不会退回，所以这里不用加锁。
CREATE FUNCTION app.document_pages_require_sealed() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE st text;
BEGIN
  SELECT b.status INTO st
    FROM app.documents d
    JOIN app.document_batches b ON b.tenant_id = d.tenant_id AND b.id = d.batch_id
   WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id;

  IF st IS NULL THEN
    RAISE EXCEPTION '找不到这个文件（不存在，或不属于当前租户）：document_id=%', NEW.document_id;
  ELSIF st <> 'sealed' THEN
    RAISE EXCEPTION '批次还没封存（当前 %），不能开始解析：document_id=%', st, NEW.document_id;
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER document_pages_require_sealed
  BEFORE INSERT ON app.document_pages
  FOR EACH ROW EXECUTE FUNCTION app.document_pages_require_sealed();

-- ============================================================
-- 4. document_chunks：检索切片（全文、型号匹配、向量三路检索都查这张表）
-- ============================================================
CREATE TABLE app.document_chunks (
  id                uuid     PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid     NOT NULL,
  project_id        uuid     NOT NULL,
  document_id       uuid     NOT NULL,
  page_no           integer  NOT NULL CHECK (page_no > 0),
  chunk_index       integer  NOT NULL CHECK (chunk_index >= 0),
  chunk_text        text     NOT NULL,
  tsv               tsvector NOT NULL,   -- 应用层用 jieba 分好词后写 to_tsvector('simple', ...)
  tokenizer_version text     NOT NULL,   -- 分词器 + 招投标词典版本；词典升级后按它重建 tsv
  embedding         public.vector,       -- 向量；维度由 embedding_model 决定，所以这里不写死
  embedding_model   text,
  FOREIGN KEY (tenant_id, project_id, document_id) REFERENCES app.documents (tenant_id, project_id, id),
  UNIQUE (tenant_id, document_id, page_no, chunk_index),
  CHECK (embedding IS NULL OR embedding_model IS NOT NULL)  -- 有向量就必须写明是哪个模型算的
);

-- 单项目内精确向量全扫（MVP 不建 HNSW 近似索引）靠这个索引先圈定项目
CREATE INDEX document_chunks_project_idx ON app.document_chunks (tenant_id, project_id);
-- 注意：下面两个 GIN 索引对受 RLS 约束的业务账号用不上（运算符不是 LEAKPROOF，不能抢在 RLS 条件前执行）。
-- 保留这两个 GIN 索引供离线排查与后续非 RLS 视图复用。
-- 中文全文检索
CREATE INDEX document_chunks_tsv_idx ON app.document_chunks USING gin (tsv);
-- 型号 / 标准号 / 编号模糊匹配（严禁用于金额匹配）
CREATE INDEX document_chunks_trgm_idx ON app.document_chunks USING gin (chunk_text public.gin_trgm_ops);

ALTER TABLE app.document_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.document_chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON app.document_chunks FOR ALL TO app_web, app_worker
  USING (tenant_id = app.current_tenant_id())
  WITH CHECK (tenant_id = app.current_tenant_id());

-- ============================================================
-- 5. 表权限
--    Web：建批次、上传 / 删除文件、封存或放弃批次、看解析结果
--    Worker：逐页解析、写切片；结标清理时删切片、清空页面内容
-- ============================================================
GRANT SELECT, INSERT ON app.document_batches TO app_web;
GRANT UPDATE (status, addendum_seq, official_issued_date) ON app.document_batches TO app_web;
GRANT SELECT ON app.document_batches TO app_worker;

GRANT SELECT, INSERT, DELETE ON app.documents TO app_web;
GRANT SELECT ON app.documents TO app_worker;

GRANT SELECT ON app.document_pages TO app_web;
GRANT SELECT, INSERT ON app.document_pages TO app_worker;
GRANT UPDATE (parse_route, parse_status, extracted_text, page_content_sha256, bbox_index_json, error_message)
  ON app.document_pages TO app_worker;

GRANT SELECT, INSERT, DELETE ON app.document_chunks TO app_worker;
GRANT UPDATE (tsv, tokenizer_version, embedding, embedding_model) ON app.document_chunks TO app_worker;

-- migrate:down

DROP TABLE app.document_chunks;
DROP TABLE app.document_pages;
DROP FUNCTION app.document_pages_require_sealed();
DROP TABLE app.documents;
DROP FUNCTION app.documents_only_while_uploading();
DROP TABLE app.document_batches;
DROP FUNCTION app.document_batches_before_update();
DROP FUNCTION app.document_batches_before_insert();
