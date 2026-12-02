#!/usr/bin/env sh
# IACP 后端容器入口：先跑数据库迁移（单次），再启动多 worker uvicorn。
set -e

echo "[entrypoint] alembic upgrade head ..."
# console script 的 sys.path 不含工作目录，`python -m` 会补上，否则导不到 app 包
cd /app
python -m alembic upgrade head

echo "[entrypoint] uvicorn 启动，WEB_CONCURRENCY=${WEB_CONCURRENCY} workers"
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "${WEB_CONCURRENCY}" \
    --proxy-headers \
    --forwarded-allow-ips "*"
