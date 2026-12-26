"""结标后物理清理。只处理已提交清理标记的项目，可重复执行。"""

import argparse
import json
import os
import sys
from contextlib import contextmanager, nullcontext
from uuid import UUID

import psycopg
from psycopg import Connection

from .config import Settings
from .db import Database
from .storage import ObjectStorage


@contextmanager
def _short_pool(conninfo: str):
    db = Database(conninfo, min_size=1, max_size=1, name="bid-precheck-purge")
    try:
        db.open()
        yield db
    finally:
        db.close()


def _clean_db(conn: Connection, tenant: UUID, project: UUID) -> dict:
    key = (tenant, project)
    pages = conn.execute(
        """UPDATE app.document_pages p SET extracted_text=NULL,bbox_index_json=NULL
             FROM app.documents d WHERE d.tenant_id=%s AND d.project_id=%s
              AND p.tenant_id=d.tenant_id AND p.document_id=d.id
              AND (p.extracted_text IS NOT NULL OR p.bbox_index_json IS NOT NULL)""", key,
    ).rowcount
    chunks = conn.execute(
        "DELETE FROM app.document_chunks WHERE tenant_id=%s AND project_id=%s", key,
    ).rowcount
    quotes = conn.execute(
        """DELETE FROM app.quote_items q USING app.review_runs r
            WHERE r.tenant_id=%s AND r.project_id=%s AND q.tenant_id=r.tenant_id AND q.run_id=r.id""", key,
    ).rowcount
    findings = conn.execute(
        """UPDATE app.review_findings f SET checkpoint_snapshot_text=NULL,diff_reason=NULL
             FROM app.review_runs r WHERE r.tenant_id=%s AND r.project_id=%s
              AND f.tenant_id=r.tenant_id AND f.run_id=r.id
              AND (f.checkpoint_snapshot_text IS NOT NULL OR f.diff_reason IS NOT NULL)""", key,
    ).rowcount
    payloads = conn.execute(
        "DELETE FROM app.audit_log_payloads WHERE tenant_id=%s AND project_id=%s", key,
    ).rowcount
    return dict(document_pages=pages, document_chunks=chunks, quote_items=quotes,
                review_findings=findings, audit_log_payloads=payloads)


def _legacy_count(conn: Connection, tenant: UUID, project: UUID) -> int:
    return conn.execute(
        """SELECT count(*) AS n FROM app.review_findings f JOIN app.review_runs r
               ON r.tenant_id=f.tenant_id AND r.id=f.run_id
            WHERE r.tenant_id=%s AND r.project_id=%s AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(f.evidence_refs_json) AS ref
                 WHERE ref ? 'quote')""", (tenant, project),
    ).fetchone()["n"]


class StorageCleanupError(RuntimeError):
    """保留已提交的数据库统计和已成功删除的对象数，供 Web 如实报告。"""

    def __init__(self, stats: dict):
        super().__init__("对象清理未完成")
        self.stats = stats


def purge_project_physical(settings: Settings, storage: ObjectStorage, tenant_id: UUID, project_id: UUID,
                           *, worker_db: Database | None = None) -> dict:
    can_clean = worker_db is not None or bool((settings.app_worker_password or "").strip())
    # Web 单独部署时也要先核实标记，不能凭传入的项目编号删除文件。
    if worker_db is not None:
        pool = nullcontext(worker_db)
    else:
        pool = _short_pool(settings.worker_conninfo() if can_clean else settings.web_conninfo())
    with pool as db:
        with db.tenant_tx(tenant_id) as conn:
            if not conn.execute(
                "SELECT 1 FROM app.projects WHERE tenant_id=%s AND id=%s AND purged_at IS NOT NULL",
                (tenant_id, project_id),
            ).fetchone():
                raise ValueError("项目不存在或尚未标记结标清理")
            legacy = _legacy_count(conn, tenant_id, project_id)
            cleanup = _clean_db(conn, tenant_id, project_id) if can_clean else None

    stats = dict(storage_deleted_count=0, db_cleanup=cleanup, legacy_quote_rows=legacy,
                 physical_cleanup_pending=True)
    prefix = f"tenants/{tenant_id}/projects/{project_id}/"
    try:
        # 先收齐分页，避免边删边翻页导致游标跳过对象。
        pages = storage.client.get_paginator("list_objects_v2").paginate(Bucket=storage.bucket, Prefix=prefix)
        keys = [item["Key"] for page in pages for item in page.get("Contents", [])]
        for key in keys:
            if not key.startswith(prefix):
                raise ValueError("对象路径超出项目范围")
            storage.delete(key)
            stats["storage_deleted_count"] += 1
    except Exception as exc:
        raise StorageCleanupError(stats) from exc
    stats["physical_cleanup_pending"] = not can_clean or legacy > 0
    return stats


def _all_purged(db: Database, tenant: UUID | None):
    if tenant is not None:
        tenants = [tenant]
    else:
        # app_worker 受强制行级安全约束。运维目录连接只枚举租户，不接触业务写入。
        dsn = os.getenv("PURGE_CATALOG_DSN")
        if not dsn:
            raise RuntimeError("全库扫描需要 PURGE_CATALOG_DSN，或加 --tenant-id 限定企业")
        with psycopg.connect(dsn) as catalog:
            catalog.execute("SET TRANSACTION READ ONLY")
            if catalog.execute("SELECT row_security_active('app.tenants'::regclass)").fetchone()[0]:
                raise RuntimeError("目录连接无法枚举全部企业，拒绝不完整的全库扫描")
            tenants = [row[0] for row in catalog.execute("SELECT id FROM app.tenants ORDER BY id")]
    for tid in tenants:
        with db.tenant_tx(tid) as conn:
            projects = conn.execute(
                "SELECT id FROM app.projects WHERE tenant_id=%s AND purged_at IS NOT NULL ORDER BY id", (tid,),
            ).fetchall()
        for project in projects:
            yield tid, project["id"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=UUID)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--project-id", type=UUID)
    group.add_argument("--all-purged", action="store_true")
    args = parser.parse_args()
    if args.project_id and not args.tenant_id:
        parser.error("--project-id 必须同时指定 --tenant-id")
    if args.all_purged and not args.tenant_id and not os.getenv("PURGE_CATALOG_DSN"):
        parser.error("全库扫描需要 PURGE_CATALOG_DSN，或加 --tenant-id 限定企业")
    settings = Settings()
    storage = ObjectStorage(settings)
    pending = False
    with _short_pool(settings.worker_conninfo()) as db:
        targets = _all_purged(db, args.tenant_id) if args.all_purged else [(args.tenant_id, args.project_id)]
        for tenant, project in targets:
            try:
                stats = purge_project_physical(settings, storage, tenant, project, worker_db=db)
            except Exception as exc:
                print(f"{project} 清理失败 {type(exc).__name__}", file=sys.stderr)
                pending = True
                continue
            print(json.dumps(dict(project_id=str(project), **stats)))
            pending |= stats["physical_cleanup_pending"]
    return int(pending)


if __name__ == "__main__":
    sys.exit(main())
