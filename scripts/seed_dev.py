"""把 db/seeds/dev_identities.json 里的测试企业、用户、项目写进本地库（可重复执行）。

用法：uv run python scripts/seed_dev.py
用超级用户 postgres 写入：按 Schema，新租户由平台运营用超级用户开通，app_web 没有建租户的权限。
只连本机 Docker 里的开发库；业务代码永远不用超级用户。
"""

import json
import sys

import psycopg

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
    if settings.db_host not in ("127.0.0.1", "localhost"):
        print(f"拒绝执行：只允许写本机开发库，当前 DB_HOST={settings.db_host}")
        return 1
    data = json.loads(settings.dev_identities_file.read_text(encoding="utf-8"))
    with psycopg.connect(
        host=settings.db_host, port=settings.db_port, dbname=settings.db_name,
        user="postgres", password=read_env()["POSTGRES_PASSWORD"],
    ) as conn:
        seed(conn, data)
    print(f"已写入 {len(data['tenants'])} 家测试企业、{len(data['users'])} 个测试用户、{len(data['projects'])} 个测试项目")
    return 0


if __name__ == "__main__":
    sys.exit(main())
