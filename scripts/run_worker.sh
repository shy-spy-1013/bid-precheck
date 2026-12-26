#!/bin/bash
# 本地开发启动后台 Worker（使用 app_worker 连库，受行级安全约束，经受控出队函数跨租户领活）。
# 先 docker compose up -d db s3 并把迁移跑到最新。
set -euo pipefail
cd "$(dirname "$0")/.."
exec uv run python -m bid_precheck.worker
