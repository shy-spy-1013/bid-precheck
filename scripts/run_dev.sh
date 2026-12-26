#!/bin/bash
# 本地开发启动后端：显式打开开发环境和开发期切换身份，只监听本机。
# 先 docker compose up -d db s3，跑完迁移后执行一次 APP_ENV=dev uv run python scripts/seed_dev.py。
set -euo pipefail
cd "$(dirname "$0")/.."
export APP_ENV=dev
export DEV_IDENTITY_SWITCH=true
exec uv run uvicorn --factory bid_precheck.app:create_app --host 127.0.0.1 --port "${WEB_PORT:-8000}" --reload --reload-dir src
