-- migrate:up
ALTER TABLE app.users ADD COLUMN is_tenant_admin boolean NOT NULL DEFAULT false;
GRANT UPDATE (is_tenant_admin) ON app.users TO app_web;

CREATE FUNCTION app.users_guard_last_tenant_admin() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF OLD.is_tenant_admin AND OLD.status = 'active'
     AND (TG_OP = 'DELETE' OR NOT NEW.is_tenant_admin OR NEW.status <> 'active')
     AND NOT EXISTS (
       SELECT 1 FROM app.users
       WHERE tenant_id = OLD.tenant_id AND id <> OLD.id AND is_tenant_admin AND status = 'active'
     ) THEN
    RAISE EXCEPTION '企业至少要保留一位在职管理员';
  END IF;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION app.users_guard_last_tenant_admin() FROM PUBLIC;
CREATE TRIGGER users_guard_last_tenant_admin
  BEFORE UPDATE OF status, is_tenant_admin OR DELETE ON app.users
  FOR EACH ROW EXECUTE FUNCTION app.users_guard_last_tenant_admin();

CREATE TABLE app.user_credentials (
  user_id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  email_normalized text NOT NULL UNIQUE
    CHECK (email_normalized = lower(btrim(email_normalized)) AND email_normalized <> ''),
  password_hash text NOT NULL CHECK (btrim(password_hash) <> ''),
  failed_attempts integer NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
  locked_until timestamptz,
  password_updated_at timestamptz NOT NULL DEFAULT now(),
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, user_id) REFERENCES app.users (tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE app.user_sessions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  user_id uuid NOT NULL,
  token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  revoked_at timestamptz,
  CHECK (expires_at > created_at),
  FOREIGN KEY (tenant_id, user_id) REFERENCES app.users (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX user_sessions_unrevoked_idx ON app.user_sessions (tenant_id, user_id)
  WHERE revoked_at IS NULL;
REVOKE ALL ON TABLE app.user_credentials, app.user_sessions FROM PUBLIC, app_web, app_worker, job_dequeuer;

-- 认证函数只在调用期间设置精确查询条件，写入仍限于当前租户。
ALTER TABLE app.user_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.user_credentials FORCE ROW LEVEL SECURITY;
CREATE POLICY auth_tenant ON app.user_credentials FOR ALL TO app_owner
  USING (tenant_id = app.current_tenant_id()) WITH CHECK (tenant_id = app.current_tenant_id());
CREATE POLICY auth_by_email ON app.user_credentials FOR SELECT TO app_owner
  USING (email_normalized = current_setting('app.auth_email', true));

ALTER TABLE app.user_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.user_sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY auth_tenant ON app.user_sessions FOR ALL TO app_owner
  USING (tenant_id = app.current_tenant_id()) WITH CHECK (tenant_id = app.current_tenant_id());
CREATE POLICY auth_by_token ON app.user_sessions FOR SELECT TO app_owner
  USING (token_hash = current_setting('app.auth_token_hash', true));

CREATE FUNCTION app.users_sync_auth_after_update() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE prior_value text := current_setting('app.tenant_id', true);
BEGIN
  PERFORM set_config('app.tenant_id', NEW.tenant_id::text, true);
  IF NEW.email IS DISTINCT FROM OLD.email AND EXISTS (
    SELECT 1 FROM app.user_credentials WHERE tenant_id = NEW.tenant_id AND user_id = NEW.id
  ) THEN
    IF btrim(coalesce(NEW.email, '')) = '' THEN
      RAISE EXCEPTION '已设置密码的账号不能清空邮箱';
    END IF;
    UPDATE app.user_credentials SET email_normalized = lower(btrim(NEW.email))
      WHERE tenant_id = NEW.tenant_id AND user_id = NEW.id;
  END IF;
  IF NEW.status = 'disabled' AND OLD.status <> 'disabled' THEN
    UPDATE app.user_sessions SET revoked_at = now()
      WHERE tenant_id = NEW.tenant_id AND user_id = NEW.id AND revoked_at IS NULL;
  END IF;
  PERFORM set_config('app.tenant_id', prior_value, true);
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION app.users_sync_auth_after_update() FROM PUBLIC;
CREATE TRIGGER users_sync_auth_after_update AFTER UPDATE OF email, status ON app.users
  FOR EACH ROW EXECUTE FUNCTION app.users_sync_auth_after_update();

CREATE FUNCTION app.auth_lookup_credential(p_email text)
RETURNS TABLE(tenant_id uuid, user_id uuid, password_hash text, failed_attempts integer, locked_until timestamptz)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE prior_value text := current_setting('app.auth_email', true);
BEGIN
  PERFORM set_config('app.auth_email', lower(btrim(p_email)), true);
  RETURN QUERY SELECT c.tenant_id, c.user_id, c.password_hash, c.failed_attempts, c.locked_until
  FROM app.user_credentials c WHERE c.email_normalized = lower(btrim(p_email));
  PERFORM set_config('app.auth_email', prior_value, true);
END
$$;

CREATE FUNCTION app.auth_record_login_result(
  p_tenant_id uuid, p_user_id uuid, p_succeeded boolean, p_max_attempts integer, p_lock_minutes integer
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE attempts integer;
BEGIN
  IF p_tenant_id IS NULL OR app.current_tenant_id() IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION '租户上下文缺失或不匹配';
  END IF;
  IF p_succeeded THEN
    UPDATE app.user_credentials SET failed_attempts = 0, locked_until = NULL
      WHERE tenant_id = p_tenant_id AND user_id = p_user_id;
  ELSE
    UPDATE app.user_credentials
       SET failed_attempts = CASE WHEN locked_until <= now() THEN 1 ELSE failed_attempts + 1 END,
           locked_until = NULL
     WHERE tenant_id = p_tenant_id AND user_id = p_user_id
     RETURNING failed_attempts INTO attempts;
    IF attempts >= p_max_attempts THEN
      UPDATE app.user_credentials SET locked_until = now() + make_interval(mins => p_lock_minutes)
        WHERE tenant_id = p_tenant_id AND user_id = p_user_id;
    END IF;
  END IF;
END
$$;

CREATE FUNCTION app.auth_create_session(
  p_tenant_id uuid, p_user_id uuid, p_token_hash text, p_ttl_seconds integer
) RETURNS TABLE(id uuid, expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF p_tenant_id IS NULL OR app.current_tenant_id() IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION '租户上下文缺失或不匹配';
  END IF;
  RETURN QUERY
    INSERT INTO app.user_sessions AS s (tenant_id, user_id, token_hash, expires_at)
    VALUES (p_tenant_id, p_user_id, p_token_hash, now() + make_interval(secs => p_ttl_seconds))
    RETURNING s.id, s.expires_at;
END
$$;

CREATE FUNCTION app.auth_lookup_session(p_token_hash text)
RETURNS TABLE(session_id uuid, tenant_id uuid, user_id uuid, expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE prior_value text := current_setting('app.auth_token_hash', true);
BEGIN
  PERFORM set_config('app.auth_token_hash', p_token_hash, true);
  RETURN QUERY SELECT s.id, s.tenant_id, s.user_id, s.expires_at FROM app.user_sessions s
  WHERE s.token_hash = p_token_hash AND s.revoked_at IS NULL AND s.expires_at > now();
  PERFORM set_config('app.auth_token_hash', prior_value, true);
END
$$;

CREATE FUNCTION app.auth_revoke_session(p_token_hash text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
DECLARE prior_value text := current_setting('app.auth_token_hash', true);
        owner_tenant uuid;
BEGIN
  PERFORM set_config('app.auth_token_hash', p_token_hash, true);
  SELECT tenant_id INTO owner_tenant FROM app.user_sessions WHERE token_hash = p_token_hash;
  IF app.current_tenant_id() IS NULL OR
     (FOUND AND app.current_tenant_id() IS DISTINCT FROM owner_tenant) THEN
    RAISE EXCEPTION '租户上下文缺失或不匹配';
  END IF;
  UPDATE app.user_sessions SET revoked_at = now()
    WHERE tenant_id = app.current_tenant_id() AND token_hash = p_token_hash AND revoked_at IS NULL;
  PERFORM set_config('app.auth_token_hash', prior_value, true);
END
$$;

CREATE FUNCTION app.auth_revoke_user_sessions(
  p_tenant_id uuid, p_user_id uuid, p_keep_session_id uuid DEFAULT NULL
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF p_tenant_id IS NULL OR app.current_tenant_id() IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION '租户上下文缺失或不匹配';
  END IF;
  UPDATE app.user_sessions SET revoked_at = now()
    WHERE tenant_id = p_tenant_id AND user_id = p_user_id AND revoked_at IS NULL
      AND id IS DISTINCT FROM p_keep_session_id;
END
$$;

CREATE FUNCTION app.auth_upsert_credential(
  p_tenant_id uuid, p_user_id uuid, p_email text, p_password_hash text
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, app, pg_temp
AS $$
BEGIN
  IF p_tenant_id IS NULL OR app.current_tenant_id() IS DISTINCT FROM p_tenant_id THEN
    RAISE EXCEPTION '租户上下文缺失或不匹配';
  END IF;
  INSERT INTO app.user_credentials AS c (tenant_id, user_id, email_normalized, password_hash)
  VALUES (p_tenant_id, p_user_id, lower(btrim(p_email)), p_password_hash)
  ON CONFLICT (user_id) DO UPDATE
    SET email_normalized = excluded.email_normalized, password_hash = excluded.password_hash,
        failed_attempts = 0, locked_until = NULL, password_updated_at = now()
    WHERE c.tenant_id = excluded.tenant_id;
  IF NOT FOUND THEN RAISE EXCEPTION '账号不属于当前企业'; END IF;
END
$$;

REVOKE ALL ON FUNCTION
  app.auth_lookup_credential(text), app.auth_record_login_result(uuid, uuid, boolean, integer, integer),
  app.auth_create_session(uuid, uuid, text, integer), app.auth_lookup_session(text),
  app.auth_revoke_session(text), app.auth_revoke_user_sessions(uuid, uuid, uuid),
  app.auth_upsert_credential(uuid, uuid, text, text)
FROM PUBLIC, app_worker, job_dequeuer;
GRANT EXECUTE ON FUNCTION
  app.auth_lookup_credential(text), app.auth_record_login_result(uuid, uuid, boolean, integer, integer),
  app.auth_create_session(uuid, uuid, text, integer), app.auth_lookup_session(text),
  app.auth_revoke_session(text), app.auth_revoke_user_sessions(uuid, uuid, uuid),
  app.auth_upsert_credential(uuid, uuid, text, text)
TO app_web;

-- migrate:down
DROP FUNCTION app.auth_upsert_credential(uuid, uuid, text, text);
DROP FUNCTION app.auth_revoke_user_sessions(uuid, uuid, uuid);
DROP FUNCTION app.auth_revoke_session(text);
DROP FUNCTION app.auth_lookup_session(text);
DROP FUNCTION app.auth_create_session(uuid, uuid, text, integer);
DROP FUNCTION app.auth_record_login_result(uuid, uuid, boolean, integer, integer);
DROP FUNCTION app.auth_lookup_credential(text);
DROP TRIGGER users_sync_auth_after_update ON app.users;
DROP FUNCTION app.users_sync_auth_after_update();
DROP TABLE app.user_sessions;
DROP TABLE app.user_credentials;
DROP TRIGGER users_guard_last_tenant_admin ON app.users;
DROP FUNCTION app.users_guard_last_tenant_admin();
REVOKE UPDATE (is_tenant_admin) ON app.users FROM app_web;
ALTER TABLE app.users DROP COLUMN is_tenant_admin;
