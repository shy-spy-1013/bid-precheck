"""企业和账号初始化。优先使用 --password-env 或交互输入，避免密码进入命令历史。"""

import argparse
import getpass
import json
import os
import sys
from uuid import UUID

import psycopg
from dotenv import dotenv_values
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from bid_precheck.auth_crypto import hash_password, normalize_email, validate_password_policy
from bid_precheck.config import REPO_ROOT


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "命令参数不正确，请使用 --help 查看用法。\n")


def arguments() -> argparse.Namespace:
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("create-tenant", "create-user", "reset-password"):
        sub = commands.add_parser(command, allow_abbrev=False)
        if command == "create-tenant":
            sub.add_argument("--tenant-name", "--name", required=True)
        if command == "create-user":
            sub.add_argument("--tenant-id", type=UUID, required=True)
            sub.add_argument("--is-tenant-admin", "--admin", action="store_true")
        if command != "reset-password":
            sub.add_argument("--display-name", "--admin-display-name", "--admin-name", required=True)
            sub.add_argument("--department")
        sub.add_argument("--email", "--admin-email", required=True)
        password = sub.add_mutually_exclusive_group()
        password.add_argument("--password", help="仅供本机临时使用，可能出现在进程列表中")
        password.add_argument("--password-env", metavar="NAME", help="存放密码的环境变量名")
    return parser.parse_args()


def connection_info() -> str:
    config = {**dotenv_values(REPO_ROOT / ".env"), **os.environ}
    if config.get("DATABASE_URL"):
        return config["DATABASE_URL"]
    if not config.get("POSTGRES_PASSWORD"):
        raise ValueError("请设置 POSTGRES_PASSWORD 或 DATABASE_URL")
    return make_conninfo(
        user="postgres", password=config["POSTGRES_PASSWORD"], dbname=config.get("DB_NAME", "bid_precheck"),
        host=config.get("DB_HOST", "127.0.0.1"), port=config.get("DB_PORT", "5432"),
    )


def read_hash(args: argparse.Namespace) -> str:
    password = args.password
    if args.password_env is not None:
        password = os.environ.get(args.password_env)
        if password is None:
            raise ValueError("指定的密码环境变量不存在")
    if password is None:
        password = getpass.getpass("新密码（输入不显示）")
    validate_password_policy(password)
    return hash_password(password)


def execute(conn: psycopg.Connection, args: argparse.Namespace, email: str, digest: str) -> dict:
    if args.command == "reset-password":
        rows = conn.execute(
            "SELECT tenant_id, id FROM app.users WHERE lower(btrim(email)) = %s ORDER BY id FOR UPDATE",
            (email,),
        ).fetchall()
        if len(rows) != 1:
            raise ValueError("邮箱未匹配到唯一账号，请核对后重试")
        tenant_id, user_id = rows[0]["tenant_id"], rows[0]["id"]
    else:
        if not args.display_name.strip():
            raise ValueError("请填写姓名")
        if args.command == "create-tenant":
            if not args.tenant_name.strip():
                raise ValueError("请填写企业名称")
            tenant_id = conn.execute(
                "INSERT INTO app.tenants (name) VALUES (%s) RETURNING id", (args.tenant_name.strip(),)
            ).fetchone()["id"]
            admin = True
        else:
            tenant_id, admin = args.tenant_id, args.is_tenant_admin
        user_id = conn.execute(
            """INSERT INTO app.users (tenant_id, display_name, email, department, is_tenant_admin)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (tenant_id, args.display_name.strip(), email, args.department, admin),
        ).fetchone()["id"]
    conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
    conn.execute("SELECT app.auth_upsert_credential(%s, %s, %s, %s)", (tenant_id, user_id, email, digest))
    if args.command == "reset-password":
        conn.execute("SELECT app.auth_revoke_user_sessions(%s, %s)", (tenant_id, user_id))
    return {"tenant_id": str(tenant_id), "user_id": str(user_id)}


def main() -> int:
    args = arguments()
    try:
        email, digest = normalize_email(args.email), read_hash(args)
        with psycopg.connect(connection_info(), row_factory=dict_row) as conn:
            result = execute(conn, args, email, digest)
    except psycopg.errors.UniqueViolation:
        print("该邮箱已被注册", file=sys.stderr)
        return 1
    except psycopg.errors.ForeignKeyViolation:
        print("企业或账号不存在", file=sys.stderr)
        return 1
    except psycopg.Error:
        print("数据库操作失败，请检查管理员连接与数据库版本", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("操作已取消", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
