# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35"]
# ///
"""检查本地 SeaweedFS 的 S3 接口：上传、按租户前缀存放、生成临时下载链接、链接过期后失效、错误密钥被拒绝。

对应 Schema v1.8 第一节（统一 S3 接口、服务端发短时效预签名 URL）与第二节第 4 条（对象 Key 由服务端按
tenants/{tenant_id}/projects/{project_id}/... 生成）。用法：uv run scripts/verify_s3.py
"""

import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def load_env() -> dict:
    env = {}
    for line in (Path(__file__).resolve().parent.parent / ".env").read_text().splitlines():
        if line.strip() and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def fetch(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        with e:
            return e.code


def main() -> int:
    env = load_env()
    endpoint = f"http://127.0.0.1:{env.get('S3_PORT', '8333')}"
    bucket = env.get("S3_BUCKET", "bid-precheck-dev")
    cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"})
    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      aws_access_key_id=env["S3_ACCESS_KEY"], aws_secret_access_key=env["S3_SECRET_KEY"], config=cfg)

    with ExitStack() as cleanup:
        cleanup.callback(s3.close)

        results = []
        def check(name: str, ok: bool, detail: str = "") -> None:
            results.append(ok)
            print(("通过  " if ok else "不通过 ") + name + (f"：{detail}" if detail and not ok else ""))

        # 1. 存储桶在启动时已建好
        names = [b["Name"] for b in s3.list_buckets().get("Buckets", [])]
        check(f"存储桶 {bucket} 已存在", bucket in names, f"现有 {names}")

        # 2. 按租户前缀上传（Key 由服务端生成，这里模拟）
        prefix = f"tenants/t-demo/projects/{uuid4().hex}/"
        key = prefix + "tender/verify_演示.txt"
        body = "本地 S3 连通性测试 · 演示数据".encode()
        cleanup.callback(s3.delete_object, Bucket=bucket, Key=key)
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="text/plain; charset=utf-8")
        with s3.get_object(Bucket=bucket, Key=key)["Body"] as stream:
            got = stream.read()
        check("上传后能原样读回（含中文文件名）", got == body)
        listed = s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("KeyCount", 0)
        check("能按租户/项目前缀列出", listed >= 1)

        # 3. 临时下载链接：有效期内能下，过期后失效
        url = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=3)
        check("临时下载链接在有效期内能下载", fetch(url) == 200)
        unsigned = url.split("?", 1)[0]
        code = fetch(unsigned)
        check("不带签名的直链下载被拒绝", code in (401, 403), f"状态码 {code}")
        time.sleep(5)
        code = fetch(url)
        check("临时下载链接过期后失效", code in (401, 403), f"状态码 {code}")

        # 4. 错误密钥被拒绝
        bad = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                           aws_access_key_id=env["S3_ACCESS_KEY"], aws_secret_access_key="wrong-secret", config=cfg)
        cleanup.callback(bad.close)
        try:
            bad.get_object(Bucket=bucket, Key=key)["Body"].close()
            check("错误密钥被拒绝", False, "居然读到了")
        except ClientError as e:
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            check("错误密钥被拒绝", status in (401, 403), f"状态码 {status}")

        return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
