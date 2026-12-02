#!/usr/bin/env bash
# 挂载 / 校验阿里云 NAS（NFSv4）
#
# 用法：
#   ./mount_nas.sh                      # 用环境变量挂载
#   NAS_DOMAIN=xxx.cn-beijing.nas.aliyuncs.com NAS_FS_ID=0xxxxx ./mount_nas.sh
#   ./mount_nas.sh --check              # 只校验当前挂载与写权限
#   ./mount_nas.sh --umount
set -euo pipefail

MOUNT_POINT="${MOUNT_POINT:-/mnt/iacp}"
NAS_DOMAIN="${NAS_DOMAIN:-}"
NAS_FS_ID="${NAS_FS_ID:-}"

check_only=0
umount_only=0
case "${1:-}" in
  --check) check_only=1 ;;
  --umount) umount_only=1 ;;
esac

if [ "$umount_only" = "1" ]; then
  umount "$MOUNT_POINT" 2>/dev/null || true
  echo "已卸载 $MOUNT_POINT"
  exit 0
fi

if [ "$check_only" = "1" ]; then
  findmnt -T "$MOUNT_POINT" >/dev/null 2>&1 && echo "已挂载：$(findmnt -T "$MOUNT_POINT" -o TARGET,SOURCE,FSTYPE -n)" \
    || { echo "未挂载 $MOUNT_POINT"; exit 1; }
  touch "$MOUNT_POINT/.write_probe" && rm -f "$MOUNT_POINT/.write_probe" \
    && echo "可写：$MOUNT_POINT" || { echo "只读或不可写：$MOUNT_POINT"; exit 1; }
  exit 0
fi

if [ -z "$NAS_DOMAIN" ] || [ -z "$NAS_FS_ID" ]; then
  echo "需要 NAS_DOMAIN 与 NAS_FS_ID（terraform output nas_mount_domain / 文件系统 ID）" >&2
  exit 2
fi

command -v mount.nfs >/dev/null 2>&1 || { echo "缺少 nfs-common：apt-get install -y nfs-common" >&2; exit 2; }

mkdir -p "$MOUNT_POINT"
if findmnt -T "$MOUNT_POINT" >/dev/null 2>&1; then
  echo "已存在挂载，先卸载：$MOUNT_POINT"
  umount "$MOUNT_POINT"
fi

mount -t nfs -o vers=4,minorversion=0,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport \
  "${NAS_DOMAIN}:/${NAS_FS_ID}" "$MOUNT_POINT" 2>/dev/null \
  || mount -t nfs -o vers=3,nolock,proto=tcp,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport \
     "${NAS_DOMAIN}:/${NAS_FS_ID}" "$MOUNT_POINT"

mkdir -p "$MOUNT_POINT"/{projects,chroma,logs}
echo "挂载完成：$(findmnt -T "$MOUNT_POINT" -o TARGET,SOURCE,FSTYPE -n)"
"$0" --check
