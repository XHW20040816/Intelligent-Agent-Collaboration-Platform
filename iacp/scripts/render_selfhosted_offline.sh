#!/usr/bin/env bash
# 把 overlays/prod-selfhosted 渲染成"可直接 kubectl apply"的清单。
#
# 存在的理由：流水线（deploy-k8s.yml）会用仓库变量替换占位符，手工线没有这一步。
# 直接 `kubectl apply -k` 会把 REPLACE_WITH_*、registry.example.com 原样带进集群，
# 而 base 里的 imagePullPolicy: Always 会把本地 import 进 containerd 的镜像
# 又逼回源站拉取——现象是 ErrImagePull，但镜像明明在。
#
# 所以这里做三件事，并且**在写盘前用 grep 当闸门**：
#   1. 渲染 overlay；
#   2. 替换域名 / 两个存储类 / 三个镜像名，并把 Always 改成 IfNotPresent；
#   3. 断言「未替换占位符 = 0」「示例仓库 = 0」「Always = 0」，任一不为 0 就
#      exit 1 且不产出文件——避免半夜手滑 apply 一份半成品。
#
# 用法（在仓库根目录）：
#   bash iacp/scripts/render_selfhosted_offline.sh \
#     --domain iacp.local --block-sc local-path --rwx-sc nfs-client \
#     --tag local --out /tmp/iacp-selfhosted.yaml
#   kubectl apply -f /tmp/iacp-selfhosted.yaml
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OVERLAY="$DIR/../deploy/k8s/overlays/prod-selfhosted"
DOMAIN="iacp.local"
BLOCK_SC="local-path"
RWX_SC="nfs-client"
TAG="local"
OUT="/tmp/iacp-selfhosted.yaml"

usage() { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="${2:?--domain 需要值}"; shift 2 ;;
    --domain=*) DOMAIN="${1#--domain=}"; shift ;;
    --block-sc) BLOCK_SC="${2:?--block-sc 需要值}"; shift 2 ;;
    --block-sc=*) BLOCK_SC="${1#--block-sc=}"; shift ;;
    --rwx-sc) RWX_SC="${2:?--rwx-sc 需要值}"; shift 2 ;;
    --rwx-sc=*) RWX_SC="${1#--rwx-sc=}"; shift ;;
    --tag) TAG="${2:?--tag 需要值}"; shift 2 ;;
    --tag=*) TAG="${1#--tag=}"; shift ;;
    --out) OUT="${2:?--out 需要路径}"; shift 2 ;;
    --out=*) OUT="${1#--out=}"; shift ;;
    --overlay) OVERLAY="${2:?--overlay 需要路径}"; shift 2 ;;
    --overlay=*) OVERLAY="${1#--overlay=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

for v in DOMAIN BLOCK_SC RWX_SC TAG; do
  [[ -n "${!v}" ]] || { echo "$v 不能为空" >&2; exit 2; }
done

[[ -d "$OVERLAY" ]] || { echo "overlay 不存在: $OVERLAY" >&2; exit 2; }

render() {
  if command -v kubectl >/dev/null 2>&1; then
    kubectl kustomize "$OVERLAY"
  elif command -v kustomize >/dev/null 2>&1; then
    kustomize build "$OVERLAY"
  else
    echo "需要 kubectl 或 kustomize 之一" >&2
    exit 2
  fi
}

TMP="$(mktemp "${OUT}.XXXXXX")"
trap 'rm -f "$TMP"' EXIT

render | sed \
  -e "s|REPLACE_WITH_PROD_DOMAIN|${DOMAIN}|g" \
  -e "s|REPLACE_WITH_BLOCK_STORAGE_CLASS|${BLOCK_SC}|g" \
  -e "s|REPLACE_WITH_RWX_STORAGE_CLASS|${RWX_SC}|g" \
  -e "s|registry.example.com/iacp-backend:REPLACE_WITH_GIT_SHA|iacp-backend:${TAG}|g" \
  -e "s|registry.example.com/iacp-agents:REPLACE_WITH_GIT_SHA|iacp-agents:${TAG}|g" \
  -e "s|registry.example.com/iacp-web:REPLACE_WITH_GIT_SHA|iacp-web:${TAG}|g" \
  -e "s|imagePullPolicy: Always|imagePullPolicy: IfNotPresent|g" \
  > "$TMP"

# 三条闸门，缺一条就不写文件。用 grep -c 而不是人眼看，是因为
# "应该都替完了吧"这种判断在凌晨两点不可靠。
status=0
gate() {
  local pattern="$1" label="$2" count
  count="$(grep -c "$pattern" "$TMP" || true)"
  printf '  %-22s %s\n' "$label" "$count"
  [[ "$count" -eq 0 ]] || status=1
}

echo "渲染闸门（都应为 0）："
gate "REPLACE_WITH" "未替换占位符"
gate "registry.example.com" "示例镜像仓库"
gate "imagePullPolicy: Always" "强制回源拉取"

if [[ "$status" -ne 0 ]]; then
  echo "闸门未通过：清单未写出（$OUT 保持原状）。" >&2
  echo "常见原因：overlay 里新增了占位符但这里没加替换规则；或 --domain/--*-sc 传了空值。" >&2
  exit 1
fi

mv "$TMP" "$OUT"
trap - EXIT

echo "已写出：$OUT"
echo "  domain=${DOMAIN} block-sc=${BLOCK_SC} rwx-sc=${RWX_SC} tag=${TAG}"
echo "下一步：kubectl apply -f ${OUT}"
