"""对象存储（统一 S3 接口）。

对象 Key 一律由服务端生成，格式 tenants/{tenant_id}/projects/{project_id}/batches/{batch_id}/{document_id}.pdf，
不接受客户端传入路径（Schema 第二节第 5 条；documents.storage_path 的 CHECK 约束在数据库层再兜一次底）。
下载、预览只发短时效的临时链接，而且只在后端核对过项目成员身份之后才发。
"""

import os
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .config import Settings
from .tracing import span


class ObjectNotFoundError(Exception):
    """对象存储中找不到指定对象（通常意味着已被结标清理或文件丢失）。"""


def object_key(tenant_id: UUID, project_id: UUID, batch_id: UUID, document_id: UUID) -> str:
    return f"tenants/{tenant_id}/projects/{project_id}/batches/{batch_id}/{document_id}.pdf"


class ObjectStorage:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        self.expires = settings.presign_expires_seconds
        options = dict(
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        self.client = boto3.client("s3", endpoint_url=settings.s3_endpoint_url(), **options)
        # SigV4 会签入 Host（含端口），必须直接用浏览器访问的地址签名。
        public = (settings.s3_public_endpoint or "").strip()
        try:
            self.presign_client = boto3.client("s3", endpoint_url=public, **options) if public else self.client
        except BaseException:
            self.client.close()
            raise

    def close(self) -> None:
        try:
            if self.presign_client is not self.client:
                self.presign_client.close()
        finally:
            self.client.close()

    def put_file(self, key: str, path: Path) -> None:
        # upload_file 对大文件自动分片上传
        with span("s3.put", size=path.stat().st_size):
            self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"ContentType": "application/pdf"})

    def download_file(self, key: str, dest: Path) -> None:
        with span("s3.get"):
            # 直接写入本次下载的私有文件，避免 SDK 另建受 umask 影响的中间文件。
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    self.client.download_fileobj(self.bucket, key, out)
            except ClientError as e:
                dest.unlink(missing_ok=True)
                err_code = str(e.response.get("Error", {}).get("Code", ""))
                http_status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if err_code in ("404", "NoSuchKey", "NotFound") or http_status == 404:
                    raise ObjectNotFoundError(key) from e
                raise
            except Exception:
                dest.unlink(missing_ok=True)
                raise

    def delete(self, key: str) -> None:
        with span("s3.delete"):
            self.client.delete_object(Bucket=self.bucket, Key=key)

    def presign_get(self, key: str, file_name: str) -> str:
        # inline：浏览器里直接预览；文件名按 RFC 5987 编码，中文不乱码
        disposition = f"inline; filename*=UTF-8''{quote(file_name)}"
        return self.presign_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key, "ResponseContentDisposition": disposition,
                    "ResponseContentType": "application/pdf"},
            ExpiresIn=self.expires,
        )
