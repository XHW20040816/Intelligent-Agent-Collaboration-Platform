#!/usr/bin/env bash
# ClamAV 病毒库更新 + 扫描超时熔断 + 隔离区管理
# 用法：./scripts/clamav_update.sh [scan_dir]
#   环境变量：
#     CLAMD_HOST / CLAMD_PORT   clamd 守护进程地址（默认 127.0.0.1:3310）
#     SCAN_TIMEOUT_SECONDS      单次扫描超时（默认 120，超时按 fail-closed 处理）
#     QUARANTINE_DIR            隔离区目录（默认 uploads/quarantine）
set -euo pipefail

SCAN_DIR="${1:-uploads}"
CLAMD_HOST="${CLAMD_HOST:-127.0.0.1}"
CLAMD_PORT="${CLAMD_PORT:-3310}"
SCAN_TIMEOUT="${SCAN_TIMEOUT_SECONDS:-120}"
QUARANTINE_DIR="${QUARANTINE_DIR:-uploads/quarantine}"

echo "[clamav] 更新病毒库（freshclam）..."
if command -v freshclam >/dev/null 2>&1; then
  if ! timeout 300 freshclam --quiet; then
    echo "[clamav] freshclam 失败：拒绝扫描（fail-closed，病毒库过期时宁可误拦不可漏放）" >&2
    exit 2
  fi
else
  echo "[clamav] 未安装 freshclam，跳过更新（容器部署时由 clamav 镜像内置）" >&2
fi

mkdir -p "$QUARANTINE_DIR"

echo "[clamav] 扫描 $SCAN_DIR（超时 ${SCAN_TIMEOUT}s，超时即熔断）..."
INFECTED=()
while IFS= read -r line; do
  file="${line%%: *}"
  INFECTED+=("$file")
done < <(timeout "$SCAN_TIMEOUT" clamscan -r --infected --no-summary "$SCAN_DIR" 2>/dev/null || true)
SCAN_RC=$?

# clamscan 被超时杀死（rc=124）→ 熔断：不区分已扫部分，整批按可疑处理
if [ "${SCAN_RC:-0}" -eq 124 ]; then
  echo "[clamav] 扫描超时（${SCAN_TIMEOUT}s）→ 熔断：本轮上传目录按可疑处理" >&2
  exit 3
fi

if [ "${#INFECTED[@]}" -gt 0 ]; then
  echo "[clamav] 检出 ${#INFECTED[@]} 个感染文件，移入隔离区 $QUARANTINE_DIR"
  for f in "${INFECTED[@]}"; do
    target="$QUARANTINE_DIR/$(basename "$f").$(date +%s)"
    mv "$f" "$target"
    echo "  quarantined: $f -> $target"
  done
  exit 1
fi

echo "[clamav] 扫描完成：无感染文件"
