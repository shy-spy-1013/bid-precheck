"""数据库连接池与「锁定租户的事务」。

规则（Schema v1.10 第二节第 1 条）：业务代码查库一律走 tenant_tx()。它在事务开头执行
set_config('app.tenant_id', ..., true)，效果等同 SET LOCAL：只在本事务内有效，事务一结束自动清空。
所以连接还回连接池后不会把上一个租户带给下一个请求；没设租户时，行级安全策略读到 0 行、写入被拒（失败关闭）。
"""

from contextlib import contextmanager
from typing import Iterator
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .tracing import span


class Database:
    def __init__(self, conninfo: str, min_size: int = 1, max_size: int = 10, *, name: str = "bid-precheck-web") -> None:
        self.pool = ConnectionPool(
            conninfo,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row},
            name=name,
        )

    def open(self) -> None:
        self.pool.open(wait=True, timeout=10)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def auth_tx(self) -> Iterator[Connection]:
        """仅用于按邮箱或令牌定位身份，不预设租户。"""
        with span("db.auth_tx"), self.pool.connection() as conn, conn.transaction():
            yield conn

    @contextmanager
    def tenant_tx(self, tenant_id: UUID) -> Iterator[Connection]:
        with span("db.tenant_tx", tenant_id=tenant_id):
            with self.pool.connection() as conn:
                with conn.transaction():
                    conn.execute("SELECT pg_catalog.set_config('app.tenant_id', %s, true)", (str(tenant_id),))
                    yield conn

    def ping(self) -> bool:
        """不设租户，只确认库连得上。"""
        with self.pool.connection() as conn:
            return conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
