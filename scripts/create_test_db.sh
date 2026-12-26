#!/bin/bash
# 只复制本地开发库的结构、权限与函数，不复制任何业务行。成功后由调用方负责删除本轮临时库。
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec -T db bash -se <<'BOOTSTRAP'
set -euo pipefail
name="bid_test_$(tr -d - < /proc/sys/kernel/random/uuid)"
[[ "$name" =~ ^bid_test_[0-9a-f]{32}$ ]]
createdb -U postgres "$name"
trap 'dropdb -U postgres "$name"' EXIT
psql -Xq -U postgres -d postgres -v ON_ERROR_STOP=1 -c "
  REVOKE ALL ON DATABASE $name FROM PUBLIC;
  GRANT CONNECT ON DATABASE $name TO app_owner, app_web, app_worker;
  GRANT TEMPORARY ON DATABASE $name TO app_owner;
  ALTER DATABASE $name SET search_path = app, public;"
pg_dump -U postgres --schema-only bid_precheck |
  psql -Xq -U postgres -d "$name" -v ON_ERROR_STOP=1 >/dev/null
echo "$name"
trap - EXIT
BOOTSTRAP
