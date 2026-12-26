"""把测试身份 JSON 写进库 / 从库里删掉。

调用方传入超级用户连接（新租户按 Schema 由平台运营用超级用户开通，app_web 没有建租户的权限）。
本模块自己不读任何密码，业务代码也不导入它。写入可重复执行：已存在的行跳过。
"""

from psycopg import Connection


def seed(conn: Connection, data: dict) -> None:
    with conn.transaction():
        for t in data["tenants"]:
            conn.execute("INSERT INTO app.tenants (id, name) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING", (t["id"], t["name"]))
        for u in data["users"]:
            conn.execute(
                "INSERT INTO app.users (id, tenant_id, email, display_name) VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (u["id"], u["tenant_id"], u.get("email"), u["display_name"]),
            )
        for p in data["projects"]:
            conn.execute(
                "INSERT INTO app.projects (id, tenant_id, name, created_by, bid_deadline) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (p["id"], p["tenant_id"], p["name"], p["created_by"], p.get("bid_deadline")),
            )
        for m in data["members"]:
            conn.execute(
                "INSERT INTO app.project_members (tenant_id, project_id, user_id, role) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (m["tenant_id"], m["project_id"], m["user_id"], m["role"]),
            )


def unseed(conn: Connection, data: dict) -> None:
    """删掉这些租户下的全部数据。只用于测试收尾，调用方必须是本机开发库的超级用户连接。

    操作记录只能新增、封存批次里的文件不能删，这些规则都由触发器守着。测试收尾时用超级用户把本会话的
    触发器临时关掉（session_replication_role = replica），删完立即恢复。业务账号做不到这一步。
    """
    tenant_ids = [t["id"] for t in data["tenants"]]
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        for table in (
            "audit_log_payloads",
            "audit_logs",
            "review_findings",
            "quote_items",
            "review_jobs",
            "review_runs",
            "document_chunks",
            "document_pages",
            "tender_lot_limits",
            "checkpoints",
            "addendum_proposals",
            "checkpoint_sets",
            "documents",
            "document_batches",
            "project_members",
            "projects",
            "users",
        ):
            conn.execute(f"DELETE FROM app.{table} WHERE tenant_id = ANY(%s::uuid[])", (tenant_ids,))
        conn.execute("DELETE FROM app.tenants WHERE id = ANY(%s::uuid[])", (tenant_ids,))
