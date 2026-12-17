#!/usr/bin/env bash
# 生成本地/内网用的自签名证书（对外生产必须换成 CA 签发的真实证书）。
#
# 用法：
#   bash iacp/deploy/nginx/generate-selfsigned.sh
#       → localhost + 127.0.0.1，给 deploy/nginx/certs/ 用（compose 形态）
#
#   bash iacp/deploy/nginx/generate-selfsigned.sh --domain iacp.local --ip 192.168.1.10
#       → 给 K8s Ingress 用：域名走 hosts 指到 Ingress 入口 IP，不买域名、不买证书
#   kubectl create secret tls iacp-tls -n iacp \
#     --cert=iacp/deploy/nginx/certs/fullchain.pem \
#     --key=iacp/deploy/nginx/certs/privkey.pem
#
# 关键点：SAN 必须显式包含真正访问用的域名。现代浏览器不再看 CN，只认
# subjectAltName；只写 CN=iacp.local 的证书会报
# NET::ERR_CERT_COMMON_NAME_INVALID，而且 Chrome 对该错误不给"继续访问"的入口，
# 看起来像"证书没生效"。
#
# --out 用于把文件写到仓库外（例如 /tmp），避免把私钥写进工作目录。
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOMAIN="localhost"
IP="127.0.0.1"
DAYS="365"
OUT="$DIR/certs"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="${2:?--domain 需要域名}"; shift 2 ;;
    --domain=*) DOMAIN="${1#--domain=}"; shift ;;
    --ip) IP="${2-}"; shift 2 ;;
    --ip=*) IP="${1#--ip=}"; shift ;;
    --days) DAYS="${2:?--days 需要天数}"; shift 2 ;;
    --days=*) DAYS="${1#--days=}"; shift ;;
    --out) OUT="${2:?--out 需要目录}"; shift 2 ;;
    --out=*) OUT="${1#--out=}"; shift ;;
    -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

command -v openssl >/dev/null 2>&1 || {
  echo "缺少 openssl（Windows 请在 Git Bash 里执行）" >&2
  exit 2
}

SAN="DNS:${DOMAIN}"
if [[ -n "$IP" ]]; then
  SAN="${SAN},IP:${IP}"
fi

mkdir -p "$OUT"
openssl req -x509 -nodes -newkey rsa:2048 -days "$DAYS" \
  -keyout "$OUT/privkey.pem" \
  -out "$OUT/fullchain.pem" \
  -subj "/CN=${DOMAIN}" \
  -addext "subjectAltName=${SAN}"
chmod 600 "$OUT/privkey.pem" 2>/dev/null || true

echo "已生成：$OUT/fullchain.pem / $OUT/privkey.pem"
echo "SAN: ${SAN}（有效期 ${DAYS} 天，仅用于本地/内网；对外必须换 CA 签发证书）"
