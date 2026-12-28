#!/bin/bash
# 检查本地数据库是否符合 Schema v1.8 的建库要求。每项打印「通过 / 不通过」，有不通过时退出码为 1。
# 对应 Schema 第五节 P1-4（UTF-8 字符分类 + 中文 pg_trgm 实测）和第二节第 3 条（账号权限）。
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a

fail=0
check() { # check 名称 期望值 实际值
  if [ "$2" = "$3" ]; then echo "通过  $1"; else echo "不通过 $1：期望「$2」，实际「$3」"; fail=1; fi
}
su() { docker compose exec -T db psql -U postgres -d bid_precheck -Atq -c "$1" 2>&1; }
# 从另一个临时容器连库，走网络 + 密码校验（容器内部的 127.0.0.1 是免密的，测不出密码对不对）
as() { docker run --rm --network "${COMPOSE_PROJECT_NAME:-bid-precheck}_default" -e PGPASSWORD="$2" pgvector/pgvector:pg17 psql -h db -U "$1" -d bid_precheck -Atq -c "$3" 2>&1; }

echo "== 建库字符集（PostgreSQL 16 起不能再用 SHOW lc_ctype，改查 pg_database）"
check "数据库编码是 UTF8" "UTF8" "$(su "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = 'bid_precheck'")"
check "字符分类不是 C（en_US.utf8）" "en_US.utf8" "$(su "SELECT datctype FROM pg_database WHERE datname = 'bid_precheck'")"

echo "== 扩展"
check "已装 vector" "1" "$(su "SELECT count(*) FROM pg_extension WHERE extname = 'vector'")"
check "已装 pg_trgm" "1" "$(su "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'")"

echo "== 中文 pg_trgm 实测"
check "「态势感知平台」能切出三元组（C 下为 0 个）" "7" "$(su "SELECT array_length(show_trgm('态势感知平台'), 1)")"
check "中文型号能模糊匹配（日志审计系统 vs 日志审计系統）" "t" "$(su "SELECT similarity('日志审计系统', '日志审计系統') > 0.3")"
check "型号写法不同也能匹配（NGFW-6000 vs NGFW 6000）" "t" "$(su "SELECT similarity('NGFW-6000', 'NGFW 6000') > 0.5")"

echo "== 账号权限"
check "没有任何业务账号能绕过行级安全" "0" "$(su "SELECT count(*) FROM pg_roles WHERE rolname IN ('app_owner','app_web','app_worker','job_dequeuer') AND (rolbypassrls OR rolsuper)")"
check "job_dequeuer 不能登录" "f" "$(su "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'job_dequeuer'")"
check "app_owner 只能显式切换成 job_dequeuer，不自动继承它的权限" "false|true" "$(su "SELECT inherit_option || '|' || set_option FROM pg_auth_members WHERE roleid = 'job_dequeuer'::regrole AND member = 'app_owner'::regrole")"
check "app 模式归 app_owner 所有" "app_owner" "$(su "SELECT nspowner::regrole FROM pg_namespace WHERE nspname = 'app'")"
check "app_web 能登录" "1" "$(as app_web "$APP_WEB_PASSWORD" "SELECT 1")"
check "app_worker 能登录" "1" "$(as app_worker "$APP_WORKER_PASSWORD" "SELECT 1")"
r=$(as app_web "$APP_WEB_PASSWORD" "CREATE TABLE public.t(x int)" | grep -c "permission denied")
check "app_web 不能在 public 里建表" "1" "$r"
r=$(as app_web "$APP_WEB_PASSWORD" "CREATE TABLE app.t(x int)" | grep -c "permission denied")
check "app_web 不能在 app 里建表（建表只归迁移）" "1" "$r"
r=$(as app_web "wrong-password" "SELECT 1" | grep -c "password authentication failed")
check "密码错了连不上" "1" "$r"
# 它没有密码，走网络连会先在密码这一步被拒；不能登录（NOLOGIN）由上面的 rolcanlogin 检查兜底
r=$(as job_dequeuer "any" "SELECT 1" | grep -c -E "not permitted to log in|password authentication failed")
check "job_dequeuer 连库被拒绝（不能登录）" "1" "$r"

exit $fail
