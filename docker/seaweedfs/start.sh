#!/bin/sh
# 用 .env 里的访问密钥生成 SeaweedFS 的 S3 身份配置，再启动单机开发模式（weed mini）。
# 只配一个身份 app：本地开发用，正式环境（阿里云 OSS）由服务端账号与 RAM 策略管控。
set -eu

cat > /tmp/s3.json <<EOF
{
  "identities": [
    {
      "name": "app",
      "credentials": [{ "accessKey": "${S3_ACCESS_KEY}", "secretKey": "${S3_SECRET_KEY}" }],
      "actions": ["Read", "Write", "List", "Tagging", "Admin"]
    }
  ]
}
EOF
chmod 644 /tmp/s3.json

# -master.telemetry=false：不向外部上报匿名统计
exec /entrypoint.sh mini -dir=/data -s3.config=/tmp/s3.json -bucket="${S3_BUCKET}" -master.telemetry=false
