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

# 技能正文只在 skill_configs 表，仓库快照随镜像提供；这里做一次幂等同步。
# 脚本语义是"快照 → 表、不夺权"：已存在的行只更新正文/描述，不动 enabled，
# 前端关掉的技能不会被重新打开；表里自建的技能不删。SEED_SKILLS=0 可跳过。
# 失败不阻塞启动：技能是数据初始化，不应让 API 整体起不来，但必须留下显式告警。
if [ "${SEED_SKILLS:-1}" = "1" ] || [ "${SEED_SKILLS}" = "true" ]; then
    echo "[entrypoint] seed_skills 同步（幂等）..."
    python scripts/seed_skills.py || echo "[entrypoint][WARN] 技能同步失败：skill_configs 可能为空，GET /api/v1/skills 将返回空列表"
fi

echo "[entrypoint] uvicorn 启动，WEB_CONCURRENCY=${WEB_CONCURRENCY} workers"
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "${WEB_CONCURRENCY}" \
    --proxy-headers \
    --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
