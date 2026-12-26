#!/bin/bash
# 跑 db/tests/ 下全部数据库测试。每个测试文件整体包在一个事务里，最后回滚，不留测试数据。
# 先执行 docker compose run --rm migrate up，把迁移跑到最新。
set -euo pipefail
cd "$(dirname "$0")/.."

db_name=
out=
finished=0
cleanup_test_database() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM
  # 收到信号时只清一次，不能继续执行后续测试或误报成功。
  if [[ $finished = 0 && $rc = 0 ]]; then rc=1; fi
  if [[ -n "$out" ]]; then rm -f "$out"; fi
  if [[ "$db_name" =~ ^bid_test_[0-9a-f]{32}$ ]]; then
    docker compose exec -T db dropdb --force -U postgres "$db_name"
  fi
  exit "$rc"
}
trap cleanup_test_database EXIT INT TERM
db_name=$(bash scripts/create_test_db.sh)
[[ "$db_name" =~ ^bid_test_[0-9a-f]{32}$ ]]
fail=0
out=$(mktemp)
# 跑前先数一下租户：隔离库应为空
before=$(docker compose exec -T db psql -U postgres -d "$db_name" -Atc "SELECT count(*) FROM app.tenants")
for f in db/tests/*.sql; do
  echo "== $(basename "$f")"
  # 只留数据库的提示信息（通过 / 不通过），丢掉查询结果表格
  if ! { cat db/tests/_setup.psql "$f" | docker compose exec -T db psql -U postgres -d "$db_name" -X -q 2>&1 >/dev/null; } \
    | sed -E 's/^psql:[^ ]+ //; s/^(NOTICE|ERROR): +//' > "$out"; then fail=1; fi
  cat "$out"
  : > "$out"
done

left=$(docker compose exec -T db psql -U postgres -d "$db_name" -Atc "SELECT count(*) FROM app.tenants")
if [ "$before" = 0 ] && [ "$left" = 0 ]; then echo "通过  测试没有在库里留下数据"; else echo "不通过 测试前 $before 个租户，测试后 $left 个"; fail=1; fi

[ $fail -eq 0 ] && echo "== 全部通过" || echo "== 有不通过项"
finished=1
exit $fail
