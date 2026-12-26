BEGIN;
SELECT pg_temp.seed_two_tenants();
\set ta 'a0000000-0000-0000-0000-000000000000'
\set tb 'b0000000-0000-0000-0000-000000000000'
\set ua 'a0000000-0000-0000-0000-000000000001'

CREATE FUNCTION pg_temp.check_auth_permissions() RETURNS void LANGUAGE plpgsql AS $$
DECLARE tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY['app.user_credentials','app.user_sessions'] LOOP
    PERFORM pg_temp.must_fail(current_user || ' 禁止直接查询 ' || tbl, 'SELECT * FROM ' || tbl, 'permission denied');
    PERFORM pg_temp.must_fail(current_user || ' 禁止直接写入 ' || tbl,
      'INSERT INTO ' || tbl || ' DEFAULT VALUES', 'permission denied');
    PERFORM pg_temp.must_fail(current_user || ' 禁止直接修改 ' || tbl,
      'UPDATE ' || tbl || ' SET user_id = NULL', 'permission denied');
    PERFORM pg_temp.must_fail(current_user || ' 禁止直接删除 ' || tbl, 'DELETE FROM ' || tbl, 'permission denied');
  END LOOP;
  PERFORM pg_temp.ok(current_user || ' 认证函数执行权限', (
    SELECT count(*) = 7 AND bool_and(has_function_privilege(oid, 'EXECUTE') = (current_user = 'app_web'))
    FROM pg_proc WHERE pronamespace = 'app'::regnamespace AND left(proname,5) = 'auth_'
  ));
END
$$;
CREATE FUNCTION pg_temp.reject_auth_writes() RETURNS void LANGUAGE plpgsql AS $$
DECLARE args text := '''a0000000-0000-0000-0000-000000000000'', ''a0000000-0000-0000-0000-000000000001''';
BEGIN
  PERFORM pg_temp.must_fail('拒绝写入登录结果',
    'SELECT app.auth_record_login_result(' || args || ', true, 5, 15)', '租户上下文');
  PERFORM pg_temp.must_fail('拒绝创建会话',
    'SELECT app.auth_create_session(' || args || ', repeat(''c'',64), 3600)', '租户上下文');
  PERFORM pg_temp.must_fail('拒绝撤销会话',
    'SELECT app.auth_revoke_session(repeat(''a'',64))', '租户上下文');
  PERFORM pg_temp.must_fail('拒绝批量撤销会话',
    'SELECT app.auth_revoke_user_sessions(' || args || ')', '租户上下文');
  PERFORM pg_temp.must_fail('拒绝修改凭证',
    'SELECT app.auth_upsert_credential(' || args || ', ''a@example.test'', ''test'')', '租户上下文');
END
$$;
SET LOCAL ROLE app_worker;
SELECT pg_temp.check_auth_permissions();
SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.check_auth_permissions();
SET LOCAL ROLE app_web;
SELECT pg_temp.check_auth_permissions();
SELECT pg_temp.as_tenant(:'ta');
SELECT app.auth_upsert_credential(:'ta', :'ua', ' A@Example.Test ', 'test');
SELECT * FROM app.auth_create_session(:'ta', :'ua', repeat('a',64), 3600);
SELECT pg_temp.as_tenant('');
SELECT pg_temp.reject_auth_writes();
SELECT pg_temp.ok('登录前可定位凭证和有效会话',
  (SELECT user_id = :'ua' FROM app.auth_lookup_credential('a@example.test')) AND
  (SELECT tenant_id = :'ta' AND user_id = :'ua' FROM app.auth_lookup_session(repeat('a',64))));
RESET ROLE;
SET LOCAL ROLE app_owner;
SELECT pg_temp.ok('查询完成后不保留邮箱或令牌的读取范围',
  NOT EXISTS (SELECT FROM app.user_credentials) AND NOT EXISTS (SELECT FROM app.user_sessions));
SELECT pg_temp.as_tenant(:'ta');
SELECT pg_temp.ok('认证函数所有者不能读取用户和企业',
  NOT EXISTS (SELECT FROM app.users) AND NOT EXISTS (SELECT FROM app.tenants));
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant(:'tb');
SELECT pg_temp.reject_auth_writes();
SELECT pg_temp.must_fail('不能用本企业编号覆盖外部账号凭证',
  $$SELECT app.auth_upsert_credential(app.current_tenant_id(), 'a0000000-0000-0000-0000-000000000001',
    'b@example.test', 'changed')$$, '账号不属于|row-level security');
SELECT pg_temp.as_tenant(:'ta');
SELECT app.auth_revoke_session(repeat('a',64));
SELECT app.auth_revoke_session(repeat('a',64));
SELECT pg_temp.ok('单会话撤销可重复', NOT EXISTS (SELECT FROM app.auth_lookup_session(repeat('a',64))));
RESET ROLE;
INSERT INTO app.user_sessions (tenant_id,user_id,token_hash,created_at,expires_at)
VALUES (:'ta', :'ua', repeat('b',64), now()-interval '1 hour', now());
SET LOCAL ROLE app_web;
SELECT pg_temp.ok('到期时立即失效', NOT EXISTS (SELECT FROM app.auth_lookup_session(repeat('b',64))));
UPDATE app.users SET email = ' New@Example.Test ', is_tenant_admin = true;
SELECT pg_temp.ok('凭证跟随邮箱变更',
  NOT EXISTS (SELECT FROM app.auth_lookup_credential('a@example.test')) AND
  (SELECT password_hash = 'test' FROM app.auth_lookup_credential('new@example.test')));
SELECT pg_temp.must_fail('凭证邮箱不允许为空', $$UPDATE app.users SET email = ' ' $$, '不能清空邮箱');
SELECT pg_temp.must_fail('不能停用唯一管理员', $$UPDATE app.users SET status = 'disabled'$$, '至少要保留');
SELECT pg_temp.must_fail('不能降级唯一管理员', 'UPDATE app.users SET is_tenant_admin = false', '至少要保留');
RESET ROLE;
SELECT pg_temp.must_fail('不能删除唯一管理员', 'DELETE FROM app.users WHERE is_tenant_admin', '至少要保留');
SET LOCAL ROLE app_web;
INSERT INTO app.users (tenant_id,email,display_name,is_tenant_admin)
VALUES (:'ta','second@example.test','第二管理员',true);
SELECT pg_temp.step($$UPDATE app.users SET is_tenant_admin = false WHERE email = 'second@example.test'$$, 1);
SELECT pg_temp.step($$UPDATE app.users SET status = 'disabled' WHERE NOT is_tenant_admin$$, 1);
UPDATE app.users SET is_tenant_admin = true, status = 'active' WHERE email = 'second@example.test';
SELECT * FROM app.auth_create_session(:'ta', :'ua', repeat('c',64), 3600);
SELECT * FROM app.auth_create_session(:'ta', :'ua', repeat('d',64), 3600);
SELECT app.auth_revoke_user_sessions(:'ta', :'ua', (SELECT session_id FROM app.auth_lookup_session(repeat('d',64))));
SELECT pg_temp.ok('批量撤销可保留指定会话',
  NOT EXISTS (SELECT FROM app.auth_lookup_session(repeat('c',64))) AND
  EXISTS (SELECT FROM app.auth_lookup_session(repeat('d',64))));
UPDATE app.users SET status = 'disabled' WHERE id = :'ua';
SELECT pg_temp.ok('双管理员可停用其中一人且会话立即失效',
  (SELECT status = 'disabled' FROM app.users WHERE id = :'ua') AND
  NOT EXISTS (SELECT FROM app.auth_lookup_session(repeat('d',64))));
ROLLBACK;
