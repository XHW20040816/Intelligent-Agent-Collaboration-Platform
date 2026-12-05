#!/usr/bin/env sh
# IACP 后端容器入口：先跑数据库迁移（单次），再启动多 worker uvicorn。
set -e

# Worker 模式：不执行迁移（只由 API 容器做一次），直接进入 Worker 主循环。
# 取值：flash_worker / pro_worker / relay_worker / notification_worker /
#       knowledge_worker / neo4j_worker
if [ -n "${WORKER_KIND}" ]; then
    echo "[entrypoint] Worker 启动: ${WORKER_KIND}"
    cd /app
    exec python -m "app.workers.${WORKER_KIND}"
fi

cd /app
# K8s 由独立 migrate Job 负责迁移；多副本 API 同时跑 alembic 会竞争 DDL 锁。
if [ "${SKIP_MIGRATIONS}" = "1" ] || [ "${SKIP_MIGRATIONS}" = "true" ]; then
    echo "[entrypoint] SKIP_MIGRATIONS=1，跳过迁移（由 iacp-migrate Job 执行）"
else
    echo "[entrypoint] alembic upgrade head ..."
    # console script 的 sys.path 不含工作目录，`python -m` 会补上，否则导不到 app 包
    python -m alembic upgrade head
fi

echo "[entrypoint] uvicorn 启动，WEB_CONCURRENCY=${WEB_CONCURRENCY} workers"
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "${WEB_CONCURRENCY}" \
    --proxy-headers \
    --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
