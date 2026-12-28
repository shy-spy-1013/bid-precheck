"""上传批次与文件。

流程：建批次（uploading）→ 逐个上传 PDF → 封存（sealed，之后文件清单定死）或放弃（aborted）。
上传规则：
- 上传经后端中转：边收边算 sha256、边卡 500 MB 上限，收完用 pypdfium2 数页数、查密码，合格才存对象存储并写库；
- 只接受 PDF；
- 同一批次内：内容指纹相同拒收、文件名相同拒收；不同批次之间不查重。

上传用 PUT，请求体就是 PDF 本身（不用 multipart 表单），文件名放在 X-File-Name 头里（URL 编码）。
这样后端能一边收一边卡上限，超限立即断开，不会先把 2 GB 写满硬盘再拒绝。
文件名不放进网址：网址可能被代理、日志记下来。

查重分两步，中间不占数据库连接（上传到对象存储可能要几分钟）：
1. 收完文件后先查一遍，明显重复的不往对象存储传；
2. 存好对象后，锁住批次再查一遍并写库。两个人同时往同一批次传同一份文件，第二个会在这里等第一个提交，然后被拒；
   被拒的那份已存进对象存储的对象随即删掉。
"""

import hashlib
import logging
import os
import tempfile
import unicodedata
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import unquote
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Path as FastApiPath, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from .. import audit
from ..authz import load_batch, pages_reprocessed, require_project_role
from ..identity import Identity, current_identity
from ..page_errors import public_page_error
from ..pdfcheck import RejectedFile, inspect_pdf
from ..storage import object_key
from ..tracing import span

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

DOC_COLUMNS = "d.id, d.batch_id, d.file_name, d.sha256, d.page_count, d.uploaded_at"


# ---------- 批次 ----------

class NewBatch(BaseModel):
    batch_type: Literal["tender_init", "addendum", "bid"]
    addendum_seq: int | None = Field(default=None, gt=0, le=2_147_483_647)
    official_issued_date: date | None = None


class SealConfirmation(BaseModel):
    expected_document_ids: list[UUID]


def _require_not_purged(project: dict) -> None:
    if project["purged_at"] is not None:
        raise HTTPException(409, "项目已做结标清理，不能再操作")


def _require_upload_allowed(project: dict, batch_type: str) -> None:
    _require_not_purged(project)
    if project["is_drill"] and batch_type != "bid":
        raise HTTPException(409, "演练项目不上传招标文件和招标变更，只可上传投标文件练习检查")


@router.post("/projects/{project_id}/batches", status_code=201)
def create_batch(project_id: UUID, body: NewBatch, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    if body.batch_type == "addendum" and (body.addendum_seq is None or body.official_issued_date is None):
        raise HTTPException(422, "招标变更要填第几次变更和发文日期")
    if body.batch_type != "addendum" and (body.addendum_seq is not None or body.official_issued_date is not None):
        raise HTTPException(422, "只有招标变更才填变更序号和发文日期")
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        # 和批次取号触发器锁同一行，拿到锁再检查清理状态和招标文件批次是否唯一。
        project = conn.execute(
            "SELECT is_drill, purged_at FROM app.projects WHERE tenant_id = %s AND id = %s FOR UPDATE",
            (identity.tenant_id, project_id),
        ).fetchone()
        _require_upload_allowed(project, body.batch_type)
        if body.batch_type == "tender_init":
            exists = conn.execute(
                "SELECT 1 FROM app.document_batches WHERE tenant_id = %s AND project_id = %s "
                "AND batch_type = 'tender_init' AND status <> 'aborted'",
                (identity.tenant_id, project_id),
            ).fetchone()
            if exists:
                raise HTTPException(409, "这个项目的招标文件已经在上传或已经封存；要重传请先放弃原来那一批")
        try:
            return conn.execute(
                """
                INSERT INTO app.document_batches
                       (tenant_id, project_id, batch_type, batch_no, addendum_seq, official_issued_date, created_by)
                VALUES (%s, %s, %s, 0, %s, %s, %s)
                RETURNING id, project_id, batch_type, batch_no, status, addendum_seq, official_issued_date, created_at
                """,
                (identity.tenant_id, project_id, body.batch_type, body.addendum_seq, body.official_issued_date,
                 identity.user_id),
            ).fetchone()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "这个变更序号已经用过了") from None


@router.get("/projects/{project_id}/batches")
def list_batches(project_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> list[dict]:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        require_project_role(conn, identity, project_id)
        batches = conn.execute(
            "SELECT id, project_id, batch_type, batch_no, status, addendum_seq, official_issued_date, created_at "
            "FROM app.document_batches WHERE tenant_id = %s AND project_id = %s ORDER BY created_at",
            (identity.tenant_id, project_id),
        ).fetchall()
        docs = conn.execute(
            f"SELECT {DOC_COLUMNS} FROM app.documents d WHERE d.tenant_id = %s AND d.project_id = %s ORDER BY d.uploaded_at",
            (identity.tenant_id, project_id),
        ).fetchall()
    for b in batches:
        b["documents"] = [d for d in docs if d["batch_id"] == b["id"]]
    return batches


def _change_status(request: Request, identity: Identity, batch_id: UUID, to: str,
                   confirmation: SealConfirmation | None = None) -> dict:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        b = load_batch(conn, identity, batch_id, lock=True)
        _require_not_purged(b)
        if b["status"] != "uploading":
            raise HTTPException(409, "这一批已经封存或放弃，不能再改")
        if to == "sealed":
            # 与上传落库、删除共用批次锁。别人更换了同名文件时数量可能不变，按编号核对。
            rows = conn.execute(
                "SELECT id FROM app.documents WHERE tenant_id = %s AND batch_id = %s",
                (identity.tenant_id, batch_id),
            ).fetchall()
            if confirmation is not None:
                expected = confirmation.expected_document_ids
                if len(rows) != len(expected) or {row["id"] for row in rows} != set(expected):
                    raise HTTPException(409, "文件清单与确认时不一致，请刷新后重新核对")
            if not rows:
                raise HTTPException(409, "这一批还没有文件，不能开始")
        conn.execute(
            "UPDATE app.document_batches SET status = %s WHERE tenant_id = %s AND id = %s",
            (to, identity.tenant_id, batch_id),
        )
    return {"id": batch_id, "status": to}


@router.post("/batches/{batch_id}/seal")
def seal_batch(batch_id: UUID, request: Request, identity: Identity = Depends(current_identity),
               confirmation: SealConfirmation | None = None) -> dict:
    """封存前核对页面上已确认的文件编号，兼容未提供清单的旧客户端。"""
    return _change_status(request, identity, batch_id, "sealed", confirmation)


@router.post("/batches/{batch_id}/abort")
def abort_batch(batch_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    return _change_status(request, identity, batch_id, "aborted")


# ---------- 上传 ----------

def _clean_file_name(raw: str) -> str:
    decoded = unquote(raw)
    if any(unicodedata.category(c) == "Cc" for c in decoded):
        raise HTTPException(422, "文件名含有非法字符，请改名后再传")
    name = decoded.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or len(name) > 255:
        raise HTTPException(422, "文件名为空、太长或含有非法字符")
    if not name.lower().endswith(".pdf"):
        raise HTTPException(422, "只接受 PDF 文件")
    if not name[:-4].replace(".", "").strip():
        raise HTTPException(422, "请在 .pdf 前填写文件名，不能只填点或空格")
    return name


def _too_large(limit: int) -> HTTPException:
    mb = 1024 * 1024
    size = f"{limit // mb} MB" if limit >= mb and limit % mb == 0 else f"{limit} 字节"
    return HTTPException(413, f"文件超过 {size}，请联系我们")


def _check_duplicates(conn, identity: Identity, batch_id: UUID, file_name: str, sha256: str | None) -> None:
    rows = conn.execute(
        "SELECT file_name, sha256 FROM app.documents WHERE tenant_id = %s AND batch_id = %s",
        (identity.tenant_id, batch_id),
    ).fetchall()
    if sha256 is not None:
        same = next((r for r in rows if r["sha256"] == sha256), None)
        if same:
            raise HTTPException(409, f"这份文件已经传过了：{same['file_name']}")
    if any(r["file_name"] == file_name for r in rows):
        raise HTTPException(409, f"这一批里已经有一个叫 {file_name} 的文件，请改名后再传，或者先删掉旧的")


def _check_upload(conn, identity: Identity, batch_id: UUID, file_name: str, sha256: str | None, *, lock: bool) -> dict:
    b = load_batch(conn, identity, batch_id, lock=lock)
    _require_upload_allowed(b, b["batch_type"])
    if b["status"] != "uploading":
        raise HTTPException(409, "这一批已经封存或放弃，不能再加文件")
    _check_duplicates(conn, identity, batch_id, file_name, sha256)
    return b


def _precheck(request: Request, identity: Identity, batch_id: UUID, file_name: str, sha256: str | None) -> dict:
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        return _check_upload(conn, identity, batch_id, file_name, sha256, lock=False)


def _insert_locked(conn, identity: Identity, batch_id: UUID, doc_id: UUID, file_name: str,
                   sha256: str, pages: int, key: str) -> dict:
    b = _check_upload(conn, identity, batch_id, file_name, sha256, lock=True)
    row = conn.execute(
        f"""
        INSERT INTO app.documents AS d (id, tenant_id, project_id, batch_id, file_name, storage_path, sha256, page_count)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING {DOC_COLUMNS}
        """,
        (doc_id, identity.tenant_id, b["project_id"], batch_id, file_name, key, sha256, pages),
    ).fetchone()
    if not b["is_drill"]:
        audit.write(conn, identity, b["project_id"], "document", doc_id, "upload")
    return row


def _store_document(request: Request, identity: Identity, project_id: UUID, batch_id: UUID,
                    file_name: str, sha256: str, pages: int, tmp: Path) -> dict:
    storage = request.app.state.storage
    doc_id = uuid4()
    key = object_key(identity.tenant_id, project_id, batch_id, doc_id)

    def discard():
        try:
            storage.delete(key)
        except Exception as exc:
            logger.warning("上传对象清理失败，结标清理时再处理（%s）", type(exc).__name__)

    # 同一个工作线程负责写入与补偿，避免等待方取消时误删正在入库的文件。
    with ExitStack() as rollback:
        rollback.callback(discard)  # 存储端可能在写入成功后才超时。
        storage.put_file(key, tmp)
        with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
            row = _insert_locked(conn, identity, batch_id, doc_id, file_name, sha256, pages, key)
            # 开始提交后若丢失回执，无法排除提交已成功，保留对象供核对或结标清理。
            rollback.pop_all()
        return row


@router.put("/batches/{batch_id}/documents", status_code=201)
async def upload_document(
    batch_id: UUID,
    request: Request,
    identity: Identity = Depends(current_identity),
    x_file_name: str = Header(..., description="文件名，URL 编码"),
) -> dict:
    settings = request.app.state.settings
    limit = settings.upload_max_bytes
    file_name = _clean_file_name(x_file_name)

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)

    # 文件还没收，先确认批次能传、文件名不重名，免得白传几百 MB
    batch = await run_in_threadpool(_precheck, request, identity, batch_id, file_name, None)

    fd, tmp_name = tempfile.mkstemp(prefix="upload-", suffix=".pdf")
    tmp = Path(tmp_name)
    try:
        with span("upload.receive") as s:
            h = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise _too_large(limit)
                    h.update(chunk)
                    f.write(chunk)
            s.set(size=size)
        if size == 0:
            raise HTTPException(422, "文件是空的")
        sha256 = h.hexdigest()

        try:
            pages = await run_in_threadpool(inspect_pdf, tmp)
        except RejectedFile as e:
            raise HTTPException(422, str(e)) from None

        await run_in_threadpool(_precheck, request, identity, batch_id, file_name, sha256)

        return await run_in_threadpool(
            _store_document, request, identity, batch["project_id"], batch_id, file_name, sha256, pages, tmp,
        )
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("上传临时文件清理失败（%s）", type(exc).__name__)


# ---------- 删除、下载 ----------

def _load_document(conn, identity: Identity, document_id: UUID) -> dict:
    d = conn.execute(
        "SELECT d.id, d.project_id, d.batch_id, d.file_name, d.storage_path, p.purged_at "
        "FROM app.documents d JOIN app.projects p ON p.tenant_id = d.tenant_id AND p.id = d.project_id "
        "WHERE d.tenant_id = %s AND d.id = %s",
        (identity.tenant_id, document_id),
    ).fetchone()
    if d is None:
        raise HTTPException(404, "文件不存在或你不是该项目成员")
    try:
        require_project_role(conn, identity, d["project_id"])
    except HTTPException as e:
        if e.status_code == 404:
            raise HTTPException(404, "文件不存在或你不是该项目成员") from None
        raise
    return d


@router.delete("/documents/{document_id}")
def delete_document(document_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    """只能删还没封存的批次里的文件（数据库触发器也会拦）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        d = _load_document(conn, identity, document_id)
        b = load_batch(conn, identity, d["batch_id"], lock=True)
        _require_not_purged(b)
        if b["status"] != "uploading":
            raise HTTPException(409, "这一批已经封存或放弃，文件不能再删")
        deleted = conn.execute(
            "DELETE FROM app.documents WHERE tenant_id = %s AND id = %s RETURNING id",
            (identity.tenant_id, document_id),
        ).fetchone()
        if deleted is None:  # 等批次锁期间另一个请求已经删掉了
            raise HTTPException(404, "文件不存在或你不是该项目成员")
        if not b["is_drill"]:
            audit.write(conn, identity, d["project_id"], "document", document_id, "delete")
    try:
        request.app.state.storage.delete(d["storage_path"])
    except Exception as exc:
        logger.warning("已移除文件的对象清理失败，结标清理时再处理（%s）", type(exc).__name__)
    return {"id": document_id, "deleted": True}


@router.get("/documents/{document_id}/url")
def document_url(document_id: UUID, request: Request, identity: Identity = Depends(current_identity)) -> dict:
    """临时预览 / 下载链接，有效期见配置 presign_expires_seconds（默认 5 分钟）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        d = _load_document(conn, identity, document_id)
        if d["purged_at"] is not None:
            raise HTTPException(410, "项目已标记结标清理，原文件不可访问")
    storage = request.app.state.storage
    return {"url": storage.presign_get(d["storage_path"], d["file_name"]), "expires_in": storage.expires}


def _check_page_run(conn, identity: Identity, batch_id: UUID, run_id: UUID | None) -> None:
    # 读取前挡住未启动的轮次，读取后再防并发重读覆盖。未指定轮次时直接看当前文件。
    if run_id and pages_reprocessed(conn, identity.tenant_id, batch_id, run_id):
        raise HTTPException(409, "这批文件已重新读取，无法查看当时的逐页记录")


@router.get("/documents/{document_id}/pages")
def list_document_pages(
    document_id: UUID, request: Request, identity: Identity = Depends(current_identity), run_id: UUID | None = None,
) -> list[dict]:
    """查看文件逐页解析状态、路线、去噪指纹与失败原因（成员可看，结标清理后回 410）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        d = _load_document(conn, identity, document_id)
        if d["purged_at"] is not None:
            raise HTTPException(410, "项目已标记结标清理，原文件及解析内容不可访问")
        _check_page_run(conn, identity, d["batch_id"], run_id)
        rows = conn.execute(
            """
            SELECT id, document_id, page_no, parse_route, parse_status, page_content_sha256, error_message
              FROM app.document_pages
             WHERE tenant_id = %s AND document_id = %s
             ORDER BY page_no
            """,
            (identity.tenant_id, document_id),
        ).fetchall()
        _check_page_run(conn, identity, d["batch_id"], run_id)
        for row in rows:
            row["error_message"] = public_page_error(row["error_message"])
        return rows


@router.get("/documents/{document_id}/pages/{page_no}")
def get_document_page(
    document_id: UUID,
    request: Request,
    page_no: int = FastApiPath(..., ge=1),
    identity: Identity = Depends(current_identity),
    run_id: UUID | None = None,
) -> dict:
    """查看单页解析全文与归一化坐标索引（供高亮定位与验收）。"""
    with request.app.state.db.tenant_tx(identity.tenant_id) as conn:
        d = _load_document(conn, identity, document_id)
        if d["purged_at"] is not None:
            raise HTTPException(410, "项目已标记结标清理，原文件及解析内容不可访问")
        _check_page_run(conn, identity, d["batch_id"], run_id)
        row = conn.execute(
            """
            SELECT id, document_id, page_no, parse_route, parse_status,
                   page_content_sha256, extracted_text, bbox_index_json, error_message
              FROM app.document_pages
             WHERE tenant_id = %s AND document_id = %s AND page_no = %s
            """,
            (identity.tenant_id, document_id, page_no),
        ).fetchone()
        _check_page_run(conn, identity, d["batch_id"], run_id)
    if row is None:
        raise HTTPException(404, "该页尚未生成解析记录")
    row["error_message"] = public_page_error(row["error_message"])
    return row
