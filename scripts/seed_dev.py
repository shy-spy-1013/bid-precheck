"""把 db/seeds/dev_identities.json 里的测试企业、用户、项目写进本地库（可重复执行）。

用法：APP_ENV=dev uv run python scripts/seed_dev.py
用超级用户 postgres 写入：按 Schema，新租户由平台运营用超级用户开通，app_web 没有建租户的权限。
只连本机 Docker 里的开发库；业务代码永远不用超级用户。
"""

import json
import os
import sys

import psycopg

from bid_precheck.auth_crypto import hash_password, validate_password_policy
from bid_precheck.config import REPO_ROOT, Settings
from bid_precheck.devtools.seed import seed


def read_env() -> dict:
    env = {}
    for line in (REPO_ROOT / ".env").read_text().splitlines():
        if line.strip() and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def main() -> int:
    settings = Settings()
    if settings.app_env != "dev":
        print("仅限本地开发演示，请显式设置 APP_ENV=dev")
        return 1
    if settings.db_host not in ("127.0.0.1", "localhost"):
        print(f"拒绝执行：只允许写本机开发库，当前 DB_HOST={settings.db_host}")
        return 1
    data = json.loads(settings.dev_identities_file.read_text(encoding="utf-8"))
    password = os.environ.get("DEV_SEED_PASSWORD", "DevPass123!")
    validate_password_policy(password)
    for user in data["users"]:
        user["password_hash"] = hash_password(password)
    with psycopg.connect(
        host=settings.db_host, port=settings.db_port, dbname=settings.db_name,
        user="postgres", password=read_env()["POSTGRES_PASSWORD"],
    ) as conn:
        seed(conn, data)
    print(f"已写入 {len(data['tenants'])} 家测试企业、{len(data['users'])} 个测试用户、{len(data['projects'])} 个测试项目")
    print("仅限本地开发演示。首次初始化使用 DEV_SEED_PASSWORD 或本地默认密码，已有密码保持不变。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
