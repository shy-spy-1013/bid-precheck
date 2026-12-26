-- 第 1 批测试：租户隔离、复合外键、列权限、is_drill 不可变。
-- 由超级用户 postgres 在一个事务里执行，用 SET LOCAL ROLE 切换成各业务账号测试；最后 ROLLBACK，不留任何数据。
-- 任何一项不通过都会立刻中断并报「不通过 …」。测试小工具和演示数据见 _setup.psql。
BEGIN;
SELECT pg_temp.seed_two_tenants();

-- ---------- 一、结构检查（以后每批新表都自动受这几条约束） ----------
SELECT pg_temp.ok('app 下每张业务表都开了 RLS，并且对表所有者也强制（FORCE）',
  NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
              WHERE n.nspname = 'app' AND c.relkind = 'r' AND c.relname <> 'schema_migrations'
                AND NOT (c.relrowsecurity AND c.relforcerowsecurity)));
SELECT pg_temp.ok('每条能写入的策略都写了 WITH CHECK',
  NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'app'
              AND cmd IN ('ALL', 'INSERT', 'UPDATE') AND with_check IS NULL));
SELECT pg_temp.ok('没有任何策略省略了 TO（省略即对所有人生效）',
  NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'app' AND 'public' = ANY (roles)));

-- ---------- 二、Web 账号，没设租户 ----------
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant('');
SELECT pg_temp.ok('没设租户：4 张表一共读到 0 行',
  (SELECT count(*) FROM app.tenants) + (SELECT count(*) FROM app.users)
  + (SELECT count(*) FROM app.projects) + (SELECT count(*) FROM app.project_members) = 0);
SELECT pg_temp.must_fail('没设租户：新建项目被拒',
  $q$INSERT INTO app.projects (tenant_id, name, created_by)
     VALUES ('a0000000-0000-0000-0000-000000000000', '无租户', 'a0000000-0000-0000-0000-000000000001')$q$,
  'row-level security');

-- ---------- 三、Web 账号，租户甲 ----------
SELECT pg_temp.as_tenant('a0000000-0000-0000-0000-000000000000');
SELECT pg_temp.ok('甲只看到自己：租户、用户、项目、成员各 1 行，且都是甲的',
  (SELECT count(*) FROM app.tenants) = 1 AND (SELECT count(*) FROM app.users) = 1
  AND (SELECT count(*) FROM app.projects) = 1 AND (SELECT count(*) FROM app.project_members) = 1
  AND NOT EXISTS (SELECT 1 FROM app.projects WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000'));
SELECT pg_temp.ok('甲能在自己租户里建项目',
  pg_temp.affected($q$INSERT INTO app.projects (tenant_id, name, created_by)
     VALUES ('a0000000-0000-0000-0000-000000000000', '甲-新项目', 'a0000000-0000-0000-0000-000000000001')$q$) = 1);
SELECT pg_temp.ok('甲能改自己项目的名称',
  pg_temp.affected($q$UPDATE app.projects SET name = '甲-政务云项目（改名）'
     WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$) = 1);
SELECT pg_temp.must_fail('甲往乙的租户里建项目被拒',
  $q$INSERT INTO app.projects (tenant_id, name, created_by)
     VALUES ('b0000000-0000-0000-0000-000000000000', '越权', 'b0000000-0000-0000-0000-000000000001')$q$,
  'row-level security');
SELECT pg_temp.ok('甲改乙的项目：一行也改不到',
  pg_temp.affected($q$UPDATE app.projects SET name = '越权'
     WHERE id = 'b0000000-0000-0000-0000-000000000002'$q$) = 0);
SELECT pg_temp.ok('甲删乙的项目成员：一行也删不到',
  pg_temp.affected($q$DELETE FROM app.project_members
     WHERE tenant_id = 'b0000000-0000-0000-0000-000000000000'$q$) = 0);
SELECT pg_temp.must_fail('甲把乙的用户拉进自己的项目被拒（复合外键）',
  $q$INSERT INTO app.project_members (tenant_id, project_id, user_id, role)
     VALUES ('a0000000-0000-0000-0000-000000000000', 'a0000000-0000-0000-0000-000000000002',
             'b0000000-0000-0000-0000-000000000001', 'tech')$q$,
  'foreign key');
SELECT pg_temp.must_fail('甲建项目时把乙的人写成创建人被拒（复合外键）',
  $q$INSERT INTO app.projects (tenant_id, name, created_by)
     VALUES ('a0000000-0000-0000-0000-000000000000', '冒名', 'b0000000-0000-0000-0000-000000000001')$q$,
  'foreign key');
SELECT pg_temp.must_fail('业务账号不能改项目的 tenant_id',
  $q$UPDATE app.projects SET tenant_id = 'b0000000-0000-0000-0000-000000000000'
     WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$,
  'permission denied');
SELECT pg_temp.must_fail('业务账号不能改 is_drill',
  $q$UPDATE app.projects SET is_drill = true WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$,
  'permission denied');
SELECT pg_temp.must_fail('业务账号不能删项目（结标只清理内容，不删项目）',
  $q$DELETE FROM app.projects WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$,
  'permission denied');
SELECT pg_temp.must_fail('成员角色只能是 tech / commercial / admin',
  $q$UPDATE app.project_members SET role = 'boss'
     WHERE project_id = 'a0000000-0000-0000-0000-000000000002'$q$,
  'check constraint');
SELECT pg_temp.must_fail('业务账号读不到迁移记录表',
  'SELECT * FROM app.schema_migrations', 'permission denied');

-- ---------- 四、Worker 账号 ----------
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('Worker 能读本租户项目，读不到乙的',
  (SELECT count(*) FROM app.projects) = 2
  AND NOT EXISTS (SELECT 1 FROM app.projects WHERE tenant_id <> 'a0000000-0000-0000-0000-000000000000'));
SELECT pg_temp.must_fail('Worker 不能建项目',
  $q$INSERT INTO app.projects (tenant_id, name, created_by)
     VALUES ('a0000000-0000-0000-0000-000000000000', 'x', 'a0000000-0000-0000-0000-000000000001')$q$,
  'permission denied');
SELECT pg_temp.must_fail('Worker 读不到用户表', 'SELECT * FROM app.users', 'permission denied');

-- ---------- 五、表所有者和出队角色 ----------
SET LOCAL ROLE app_owner;
SELECT pg_temp.ok('表所有者 app_owner 也受 RLS 约束：设了租户甲也读到 0 行（FORCE 生效）',
  (SELECT count(*) FROM app.projects) = 0);
SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('job_dequeuer 无权读项目表', 'SELECT * FROM app.projects', 'permission denied');

-- ---------- 六、超级用户也改不了 is_drill ----------
RESET ROLE;
SELECT pg_temp.must_fail('连超级用户直接改 is_drill 也被触发器拒绝',
  $q$UPDATE app.projects SET is_drill = true WHERE id = 'a0000000-0000-0000-0000-000000000002'$q$,
  '不能修改 is_drill');

ROLLBACK;
