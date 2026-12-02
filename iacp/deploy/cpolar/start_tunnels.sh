#!/usr/bin/env bash
# IACP 公网演示隧道一键启动（Linux / macOS）
#
# 用法：
#   export CPOLAR_AUTHTOKEN="<token>"
#   ./start_tunnels.sh            # 渲染配置 -> 启动 6 条隧道 -> 输出公网地址
#   ./start_tunnels.sh --dry-run  # 只打印隧道映射，不启动
#   ./start_tunnels.sh --stop     # 停止 cpolar 进程
#
# 配置文件路径：Linux 默认 /usr/local/etc/cpolar/cpolar.yml（可用 CPOLAR_CONFIG 覆盖）
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
CONFIG="${CPOLAR_CONFIG:-/usr/local/etc/cpolar/cpolar.yml}"
LOG="$HERE/cpolar.stdout.log"
URLS="$HERE/public_urls.json"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --stop)
      pkill -f 'cpolar start-all' || true
      echo "已停止 cpolar 隧道（systemd 服务可用 sudo systemctl stop cpolar）"
      exit 0 ;;
  esac
done

if ! command -v cpolar >/dev/null 2>&1; then
  echo "未检测到 cpolar。安装：curl -L https://www.cpolar.com/static/downloads/install-release-cpolar.sh | sudo bash"
  [ "$DRY_RUN" -eq 1 ] || exit 2
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "隧道映射："
  echo "  iacp-backend      -> 127.0.0.1:8000"
  echo "  iacp-agent-code   -> 127.0.0.1:8001"
  echo "  iacp-agent-test   -> 127.0.0.1:8002"
  echo "  iacp-agent-review -> 127.0.0.1:8003"
  echo "  iacp-agent-doc    -> 127.0.0.1:8004"
  echo "  iacp-web          -> 127.0.0.1:5173"
  exit 0
fi

: "${CPOLAR_AUTHTOKEN:?缺少 CPOLAR_AUTHTOKEN，见 https://dashboard.cpolar.com/auth}"
sed "s/__AUTHTOKEN__/$CPOLAR_AUTHTOKEN/" "$HERE/cpolar.yml.example" > "$CONFIG"
echo "配置已写入 $CONFIG"

cpolar start-all -config="$CONFIG" -log=stdout > "$LOG" 2>&1 &
sleep 6

python3 - "$LOG" "$URLS" <<'PY'
import json, re, sys
log, out = sys.argv[1], sys.argv[2]
text = open(log, encoding='utf-8', errors='ignore').read()
rows, seen = [], {}
for line in text.splitlines():
    m = re.search(r'Forwarding\s+https?://(\S+)\s+->\s+(?:http://)?(?:localhost|127\.0\.0\.1):(\d+)', line)
    if m:
        port, host = int(m.group(2)), m.group(1)
        seen.setdefault(port, 'https://' + host)
labels = {8000: 'iacp-backend', 8001: 'iacp-agent-code', 8002: 'iacp-agent-test',
          8003: 'iacp-agent-review', 8004: 'iacp-agent-doc', 5173: 'iacp-web'}
for port, name in labels.items():
    if port in seen:
        rows.append({'tunnel': name, 'local': f'127.0.0.1:{port}', 'url': seen[port]})
        print(f"{name:<18} -> {seen[port]}")
if not rows:
    print('未解析到公网地址，请查看', log)
    sys.exit(4)
json.dump(rows, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
print('地址已保存', out)
PY

python3 "$HERE/verify_public_urls.py" || true
