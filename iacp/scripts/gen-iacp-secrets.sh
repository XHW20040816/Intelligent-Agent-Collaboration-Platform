#!/usr/bin/env bash
# 生成 iacp-secrets 的 KEY=VALUE 文件（默认 ./IACP_SECRETS_ENV），零成本、纯本机随机数。
#
# 为什么需要一个生成器，而不是在文档里逐行写 `openssl rand`：
# 自建数据面有几对值**必须完全一致**，分头手写就会出现"认证失败"这种看起来
# 像网络问题的故障：
#   POSTGRES_PASSWORD ←→ DATABASE_URL 里的密码
#   REDIS_PASSWORD    ←→ REDIS_URL 里的密码
#   KAFKA_SASL_*      ←→ broker 的 JAAS 用户库 + 客户端连接配置
# 本脚本一次生成，三对值同源；并把结果直接写成 kubectl 认的 env 文件。
#
# 用法（在仓库根目录执行）：
#   bash iacp/scripts/gen-iacp-secrets.sh            # 写 ./IACP_SECRETS_ENV
#   bash iacp/scripts/gen-iacp-secrets.sh --with-neo4j
#   kubectl create secret generic iacp-secrets -n iacp \
#     --from-env-file=./IACP_SECRETS_ENV
#
# 已有同名文件时直接拒绝覆盖：覆盖等于把另一套环境正在用的密钥换掉，
# 已加密的 Agent API Key 会再也解不开（ENCRYPTION_KEY 变了）。
#
# 字符集刻意只用十六进制 / URL-safe base64：
#   * Kafka：apache/kafka 镜像把 KAFKA_* 环境变量转成 broker 配置时会去掉
#     值里的引号，密码若含引号、空格或分号会让 JAAS 解析失败；
#   * Redis：密码直接进 URL，省掉百分号编码这一层出错可能；
#   * 生成的 ENCRYPTION_KEY 是 Fernet 格式（32 字节 urlsafe base64，44 字符），
#     后端启动时会校验，格式不对直接拒绝启动。
set -euo pipefail
umask 077

OUT="./IACP_SECRETS_ENV"
WITH_NEO4J=0

usage() {
  sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out)
      [[ $# -ge 2 ]] || { echo "--out 需要路径" >&2; exit 2; }
      OUT="$2"
      shift 2
      ;;
    --out=*)
      OUT="${1#--out=}"
      shift
      ;;
    --with-neo4j)
      WITH_NEO4J=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1（支持 --out PATH / --with-neo4j）" >&2
      exit 2
      ;;
  esac
done

command -v openssl >/dev/null 2>&1 || {
  echo "缺少 openssl：无法生成本地随机密钥（Linux/macOS 自带，Windows 请在 Git Bash 里执行）" >&2
  exit 2
}

if [[ -e "$OUT" ]]; then
  echo "目标文件已存在，拒绝覆盖: $OUT" >&2
  echo "如确认要重新生成（会更换 ENCRYPTION_KEY），先 mv 走旧文件。" >&2
  exit 1
fi

rand_hex() { openssl rand -hex "$1"; }

# Fernet key = 32 字节的 urlsafe base64；openssl 输出带换行，必须去掉，
# 且 '+' '/' 要换成 '-' '_'，否则后端按 Fernet 校验会失败。
fernet_key() { openssl rand -base64 32 | tr -d '\n' | tr '+/' '-_'; }

PG_PASSWORD="$(rand_hex 16)"
REDIS_PASSWORD="$(rand_hex 16)"
KAFKA_PASSWORD="$(rand_hex 16)"

TMP="$(mktemp "${OUT}.XXXXXX")"
trap 'rm -f "$TMP"' EXIT

{
  echo "# 由 scripts/gen-iacp-secrets.sh 生成；含明文密钥，不要提交进仓库。"
  echo "# 集群内自建数据面（overlays/prod-selfhosted*）：以下三组值必须同源使用。"
  echo "POSTGRES_PASSWORD=${PG_PASSWORD}"
  echo "DATABASE_URL=postgresql+asyncpg://postgres:${PG_PASSWORD}@postgres:5432/iacp"
  echo "REDIS_PASSWORD=${REDIS_PASSWORD}"
  echo "REDIS_URL=redis://:${REDIS_PASSWORD}@redis:6379/0"
  echo "# Kafka 固定为集群内自建 broker：kafka:9092 + SASL_PLAINTEXT。"
  echo "# 不要改成 SASL_SSL / iacp-kafka-bootstrap:9093：那是 Strimzi 用它自建 CA"
  echo "# 签发的 TLS 监听器，而后端 app/pro/bus.py 没有 CA 配置入口，"
  echo "# 改过去会稳定 CERTIFICATE_VERIFY_FAILED（详见 deploy/k8s/base/README.md）。"
  echo "KAFKA_SASL_USERNAME=iacp"
  echo "KAFKA_SASL_PASSWORD=${KAFKA_PASSWORD}"
  echo "# 应用密钥：production 缺少 JWT_SECRET_KEY / ENCRYPTION_KEY 时后端拒绝启动"
  echo "JWT_SECRET_KEY=$(rand_hex 32)"
  echo "ENCRYPTION_KEY=$(fernet_key)"
  echo "BOOTSTRAP_ADMIN_TOKEN=$(rand_hex 24)"
  echo "AGENT_TOKEN=$(rand_hex 24)"
  echo "AGENT_TASK_TOKEN=$(rand_hex 24)"
  echo "EVENT_SIGNING_KEY=$(rand_hex 32)"
  if [[ "$WITH_NEO4J" -eq 1 ]]; then
    NEO4J_PASSWORD="$(rand_hex 16)"
    echo "# 仅在使用托管 Neo4j 或集群内 neo4j 时需要"
    echo "NEO4J_PASSWORD=${NEO4J_PASSWORD}"
    # 集群内 neo4j 容器只认 NEO4J_AUTH，格式固定 neo4j/<密码>
    echo "NEO4J_AUTH=neo4j/${NEO4J_PASSWORD}"
  fi
} > "$TMP"

mv "$TMP" "$OUT"
trap - EXIT
chmod 600 "$OUT" 2>/dev/null || true

cat >&2 <<EOF
已生成 ${OUT}（权限 600，已在 .gitignore 中忽略）。
下一步二选一：
  # A. 只建/更新 Secret（namespace 已存在）
  kubectl create secret generic iacp-secrets -n iacp --from-env-file=${OUT}
  # B. 连 namespace 与 regcred 一起准备（幂等，会校验 ENCRYPTION_KEY 指纹）
  python iacp/scripts/k8s_bootstrap.py --namespace iacp --env-file ${OUT} \\
    --registry ghcr.io --registry-user <user> --registry-token <PAT>

注意：Kafka 沿用集群内自建 broker（kafka:9092 + SASL_PLAINTEXT），
broker 的 user_<用户名> JAAS 与这里生成的账号密码同源；不要改成
SASL_SSL/9093（Strimzi 监听器需要客户端信任其 CA，后端暂无该配置入口）。
EOF
