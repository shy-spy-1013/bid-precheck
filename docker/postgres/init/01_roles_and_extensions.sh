#!/bin/bash
# 第一次建库时执行一次：装扩展、建 app 模式、建账号。表结构不在这里建，交给 2.2 的迁移脚本。
# 依据：Schema v1.8 第二节第 3 条（非特权账号、FORCE RLS、job_dequeuer 受控出队）、第一节（pgvector / pg_trgm）。
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username postgres --dbname bid_precheck \
  -v owner_pw="$APP_OWNER_PASSWORD" -v web_pw="$APP_WEB_PASSWORD" -v worker_pw="$APP_WORKER_PASSWORD" <<'SQL'
-- 1. 扩展：向量检索 + 型号/编号模糊匹配（需要超级用户安装，所以在这里装，不放进迁移）
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 2. 账号。全部 NOSUPERUSER、NOBYPASSRLS：谁都不能绕过租户隔离
--    app_owner   ：表的所有者，只给迁移脚本用，业务代码不用它连库
--    app_web     ：Web 后端连库用
--    app_worker  ：后台 Worker 连库用
--    job_dequeuer：领任务函数的所有者，不能登录（NOLOGIN），只在 2.2 授 review_jobs 一张表的权限
CREATE ROLE app_owner    LOGIN   NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'owner_pw';
CREATE ROLE app_web      LOGIN   NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'web_pw';
CREATE ROLE app_worker   LOGIN   NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'worker_pw';
CREATE ROLE job_dequeuer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
-- 迁移账号要能把「领任务函数」的所有者设为 job_dequeuer（第 4 批迁移）。
-- INHERIT FALSE：app_owner 平时不自动带上 job_dequeuer 的权限；SET TRUE：只允许在迁移里显式切换过去
GRANT job_dequeuer TO app_owner WITH INHERIT FALSE, SET TRUE;

-- 3. 业务表统一放在 app 模式里，由 app_owner 所有；public 模式不许任何人建表
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA app AUTHORIZATION app_owner;
GRANT USAGE ON SCHEMA app TO app_web, app_worker, job_dequeuer;

-- 4. 数据库级权限：只允许这三个账号连这个库
REVOKE ALL ON DATABASE bid_precheck FROM PUBLIC;
GRANT CONNECT ON DATABASE bid_precheck TO app_owner, app_web, app_worker;
GRANT TEMPORARY ON DATABASE bid_precheck TO app_owner;

-- 5. 默认找表先找 app 模式
ALTER DATABASE bid_precheck SET search_path = app, public;
SQL

echo "bid_precheck：扩展、app 模式与 4 个账号已建好"
