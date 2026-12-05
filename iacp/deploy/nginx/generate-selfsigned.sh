#!/usr/bin/env bash
# 生成本地测试用自签名证书。生产环境必须换成 CA 签发的真实证书。
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$DIR/certs"
openssl req -x509 -nodes -newkey rsa:2048 -days 365 \
  -keyout "$DIR/certs/privkey.pem" \
  -out "$DIR/certs/fullchain.pem" \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
chmod 600 "$DIR/certs/privkey.pem"
echo "已生成：$DIR/certs/fullchain.pem / privkey.pem（仅用于本地测试）"
