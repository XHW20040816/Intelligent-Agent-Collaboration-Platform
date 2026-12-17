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
  # 只做 root 的 touch 探测是不够的：root 在 NFS 上通常哪儿都能写，
  # 但容器里是 uid 10001。这里直接比对属主，提前暴露"挂载成功但容器写不进去"。
  for d in "$MOUNT_POINT"/projects "$MOUNT_POINT"/chroma "$MOUNT_POINT"/logs "$MOUNT_POINT"/hf; do
    if [ ! -d "$d" ]; then
      echo "缺少目录：$d（先执行不带 --check 的本脚本）"; exit 1
    fi
    owner="$(stat -c %u "$d" 2>/dev/null || echo '?')"
    if [ "$owner" != "10001" ]; then
      echo "属主不是 10001（$d 当前为 $owner）：容器内无法写入，执行 chown -R 10001:10001 $d" >&2
      exit 1
    fi
  done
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

mkdir -p "$MOUNT_POINT"/{projects,chroma,logs,hf}
# 属主对齐容器运行用户（backend/Dockerfile: USER 10001）。宿主机 root
# 建出来的目录属于 root，容器内 10001 写不进去：/app/logs 不可写会在
# config.py 导入阶段就抛异常（makedirs + 文件日志 sink），后端直接起不来。
# NAS 权限组若为 root_squash，这里 chown 会失败，需要先在 NAS 控制台改成
# no_root_squash，或用 uid=10001 的账号创建目录。
chown -R 10001:10001 "$MOUNT_POINT"/{projects,chroma,logs,hf} 2>/dev/null \
  || echo "警告：chown 10001:10001 失败（NAS 可能是 root_squash），容器内可能无法写入项目产物与日志" >&2
echo "挂载完成：$(findmnt -T "$MOUNT_POINT" -o TARGET,SOURCE,FSTYPE -n)"
"$0" --check
