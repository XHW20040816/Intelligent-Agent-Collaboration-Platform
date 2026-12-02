#!/usr/bin/env bash
# ============================================================
# IACP 后端 - 多 worker 一键启动脚本 (Linux / macOS / Git Bash)
#
# 自动完成:
#   1. 若 Redis 未运行，用项目内便携版 Redis 启动（Windows）
#   2. 以 WEB_CONCURRENCY 指定的 worker 数启动后端
#
# 用法:
#   ./start_multiworker.sh          默认 4 个 worker
#   WEB_CONCURRENCY=8 ./start_multiworker.sh
# ============================================================
set -euo pipefail

cd "$(dirname "$0")"

REDIS_DIR="../redis"
if command -v redis-cli >/dev/null 2>&1; then
    CLI="redis-cli"
elif [ -x "$REDIS_DIR/redis-cli.exe" ]; then
    CLI="$REDIS_DIR/redis-cli.exe"
else
    CLI=""
fi

if [ -n "$CLI" ] && [ "$("$CLI" ping 2>/dev/null || true)" != "PONG" ]; then
    echo "[IACP] Redis 未运行，正在启动便携版 Redis..."
    if [ -x "$REDIS_DIR/redis-server.exe" ]; then
        "$REDIS_DIR/redis-server.exe" "$REDIS_DIR/redis.conf" &
    elif command -v redis-server >/dev/null 2>&1; then
        redis-server --daemonize yes
    fi
    sleep 2
fi

if [ -n "$CLI" ] && [ "$("$CLI" ping 2>/dev/null || true)" = "PONG" ]; then
    echo "[IACP] Redis 状态: OK"
else
    echo "[IACP] 提示: 未检测到 Redis，多 worker 模式将在启动时拒绝运行"
fi

# 优先使用项目虚拟环境的 python
if [ -x "./venv/Scripts/python.exe" ]; then
    PY="./venv/Scripts/python.exe"
elif [ -x "./venv/bin/python" ]; then
    PY="./venv/bin/python"
else
    PY="python"
fi

WORKERS="${WEB_CONCURRENCY:-4}"
export WEB_CONCURRENCY="$WORKERS"
echo "[IACP] 启动后端: ${WORKERS} workers (${PY})"
exec "$PY" -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers "$WORKERS"
