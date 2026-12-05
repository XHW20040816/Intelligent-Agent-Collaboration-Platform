#!/usr/bin/env bash
# IACP 生产备份（阿里云 ECS + RDS for PostgreSQL + NAS）
#
# 做什么：
#   1) 用官方 postgres 客户端镜像对 DATABASE_URL 做一次逻辑备份（plain SQL + gzip）；
#   2) 把 NAS 上的项目产物与向量库打成 tar.gz；
#   3) 按 KEEP_DAYS 清理过期文件；
#   4) 任一步失败以非 0 退出，交给 cron/systemd 告警。
#
# 为什么不在宿主机直接跑 pg_dump：ECS 默认只装 Docker，没有 postgresql-client；
# 用 postgres:16-alpine 容器避免在业务机器上再装一套数据库工具，版本也与
# RDS PostgreSQL 16 对齐（pg_dump 版本低于服务端会直接拒绝导出）。
#
# 用法：
#   cd deploy/aliyun
#   ENV_FILE=.env.production ./scripts/backup.sh
#   BACKUP_DIR=/mnt/iacp/backups KEEP_DAYS=14 ./scripts/backup.sh
#
# 建议的 crontab（每天 03:10，与 K8s 的备份 CronJob 错开）：
#   10 3 * * * cd /opt/iacp/deploy/aliyun && ./scripts/backup.sh >> /var/log/iacp-backup.log 2>&1
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ALIYUN_DIR="$(dirname "$SCRIPT_DIR")"
ENV_FILE="${ENV_FILE:-$ALIYUN_DIR/.env.production}"
# NAS 挂载点下的独立目录：与业务产物分开，产物写满不会影响备份
BACKUP_DIR="${BACKUP_DIR:-/mnt/iacp/backups}"
KEEP_DAYS="${KEEP_DAYS:-7}"
PG_IMAGE="${PG_IMAGE:-postgres:16-alpine}"

if [ ! -f "$ENV_FILE" ]; then
  echo "找不到环境文件: $ENV_FILE（先 cp .env.production.example .env.production 并填写）" >&2
  exit 2
fi

# 只做 KEY=VALUE 的字面读取，不 source：.env 里的特殊字符不应被 shell 解释。
read_env() {
  grep -E "^${1}=" "$ENV_FILE" | tail -n 1 | cut -d= -f2-
}

DATABASE_URL="$(read_env DATABASE_URL)"
if [ -z "$DATABASE_URL" ]; then
  echo "环境文件里缺少 DATABASE_URL: $ENV_FILE" >&2
  exit 2
fi

# SQLAlchemy 的 postgresql+asyncpg:// 不是 libpq 能识别的 scheme
DB_URI="$(printf '%s' "$DATABASE_URL" | sed 's|^postgresql+asyncpg://|postgresql://|')"

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
PG_FILE="$BACKUP_DIR/iacp-$STAMP.sql.gz"

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker：本脚本依赖 postgres 客户端容器执行 pg_dump" >&2
  exit 2
fi

# 失败时删除半截文件：它看起来像一份可用备份，真正回滚时才发现读不出来。
cleanup() {
  if [ -f "$PG_FILE" ] && [ ! -s "$PG_FILE" ]; then
    rm -f "$PG_FILE"
  fi
}
trap cleanup EXIT

echo "[backup] $(date -Is) 数据库导出 -> $PG_FILE"
# 备份内容直接走 stdout，由宿主机 gzip 落盘：容器不需要挂载 NAS，
# 也不会在共享存储上留下 root 属主的文件。
if ! docker run --rm "$PG_IMAGE" \
      pg_dump --no-owner --no-privileges --format=plain "$DB_URI" | gzip -6 > "$PG_FILE"; then
  echo "[backup] pg_dump 失败" >&2
  exit 1
fi
if [ ! -s "$PG_FILE" ]; then
  echo "[backup] 备份文件为空，判定失败" >&2
  exit 1
fi

# 产物与向量库：NAS 挂载点下的 projects / chroma（见 docker-compose.prod.yml）。
# 目录不存在时跳过而不是失败：只跑数据库的部署形态同样应能备份成功。
NAS_ROOT="${NAS_ROOT:-/mnt/iacp}"
FILES_FILE="$BACKUP_DIR/uploads-$STAMP.tar.gz"
ARCHIVE_DIRS=()
for name in projects chroma; do
  [ -d "$NAS_ROOT/$name" ] && ARCHIVE_DIRS+=("$name")
done
if [ "${#ARCHIVE_DIRS[@]}" -gt 0 ]; then
  echo "[backup] 产物归档 -> $FILES_FILE"
  if ! tar -czf "$FILES_FILE" -C "$NAS_ROOT" "${ARCHIVE_DIRS[@]}"; then
    echo "[backup] 产物归档失败" >&2
    exit 1
  fi
else
  echo "[backup] $NAS_ROOT 下没有 projects/chroma，跳过产物归档"
fi

echo "[backup] 清理 ${KEEP_DAYS} 天前的备份"
find "$BACKUP_DIR" -maxdepth 1 -type f \
  \( -name 'iacp-*.sql.gz' -o -name 'uploads-*.tar.gz' \) \
  -mtime +"$KEEP_DAYS" -delete

echo "[backup] 完成"
ls -lh "$PG_FILE"
[ -f "$FILES_FILE" ] && ls -lh "$FILES_FILE"
# NAS 快照/异地：OSS 的异地副本建议在 NAS 或 OSS 侧配置生命周期与跨区域复制；
# 如需在脚本内直接上传，可在这一步追加 `ossutil64 cp` 或 `aliyun oss cp`。
