#!/bin/bash
# 按 .env.example 生成本地 .env，密码全部随机。已有 .env 时不覆盖。
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env ]; then
  echo ".env 已存在，没有覆盖。要重新生成，请先手动删掉它（注意：数据库里的账号密码不会跟着变）。"
  exit 0
fi

rand() { dd if=/dev/urandom bs=2048 count=1 2>/dev/null | LC_ALL=C tr -dc 'A-Za-z0-9' | cut -c 1-"$1"; }

sed -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(rand 24)/" \
    -e "s/^APP_OWNER_PASSWORD=.*/APP_OWNER_PASSWORD=$(rand 24)/" \
    -e "s/^APP_WEB_PASSWORD=.*/APP_WEB_PASSWORD=$(rand 24)/" \
    -e "s/^APP_WORKER_PASSWORD=.*/APP_WORKER_PASSWORD=$(rand 24)/" \
    -e "s/^S3_ACCESS_KEY=.*/S3_ACCESS_KEY=dev$(rand 17)/" \
    -e "s/^S3_SECRET_KEY=.*/S3_SECRET_KEY=$(rand 40)/" \
    .env.example > .env
chmod 600 .env
echo "已生成 .env（只有你自己能读）"
