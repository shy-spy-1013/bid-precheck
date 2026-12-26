"""操作记录（audit_logs + audit_log_payloads，只追加）。

严格遵循 Schema 规则：
1. 和业务改动写在同一个事务里：业务成功才有记录，业务回滚记录也一起回滚；
2. 有详情（payload）时单向写入：先插主表（同 SQL 算 app.payload_sha256(payload)），再插副表；
   结标清理时 Worker 可物理删除副表，主表与内容指纹原封不动；
3. 演练项目不写（数据库触发器会拒绝），调用方要先判断。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from .identity import Identity


def _insert_audit(
    conn: Connection,
    *,
    tenant_id: UUID,
    project_id: UUID | None,
    target_type: str,
    target_id: UUID,
    action: str,
    operator_id: UUID | None,
    reason: str | None = None,
    payload: Any = None,
) -> UUID:
    if payload is None:
        row = conn.execute(
            """
            INSERT INTO app.audit_logs
                   (tenant_id, project_id, target_type, target_id, action, operator_id, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (tenant_id, project_id, target_type, target_id, action, operator_id, reason),
        ).fetchone()
        assert row is not None
        return row["id"]

    payload_jsonb = Jsonb(payload)
    row = conn.execute(
        """
        INSERT INTO app.audit_logs
               (tenant_id, project_id, target_type, target_id, action, operator_id, reason, payload_sha256)
        VALUES (%s, %s, %s, %s, %s, %s, %s, app.payload_sha256(%s::jsonb))
        RETURNING id
        """,
        (tenant_id, project_id, target_type, target_id, action, operator_id, reason, payload_jsonb),
    ).fetchone()
    assert row is not None
    audit_log_id: UUID = row["id"]
    conn.execute(
        """
        INSERT INTO app.audit_log_payloads (tenant_id, project_id, audit_log_id, before_after_json)
        VALUES (%s, %s, %s, %s)
        """,
        (tenant_id, project_id, audit_log_id, payload_jsonb),
    )
    return audit_log_id


def write(
    conn: Connection,
    identity: Identity,
    project_id: UUID | None,
    target_type: str,
    target_id: UUID,
    action: str,
    *,
    reason: str | None = None,
    payload: Any = None,
) -> UUID:
    """记一条人工发起的操作记录（可选理由与前后内容副表）。"""
    return _insert_audit(
        conn,
        tenant_id=identity.tenant_id,
        project_id=project_id,
        target_type=target_type,
        target_id=target_id,
        action=action,
        operator_id=identity.user_id,
        reason=reason,
        payload=payload,
    )


def write_system(
    conn: Connection,
    tenant_id: UUID,
    project_id: UUID,
    target_type: str,
    target_id: UUID,
    action: str,
    *,
    reason: str | None = None,
    payload: Any = None,
) -> UUID:
    """记一条系统自动执行的操作记录（operator_id 为空，数据库仅允许 inherit / data_purge）。"""
    return _insert_audit(
        conn,
        tenant_id=tenant_id,
        project_id=project_id,
        target_type=target_type,
        target_id=target_id,
        action=action,
        operator_id=None,
        reason=reason,
        payload=payload,
    )
