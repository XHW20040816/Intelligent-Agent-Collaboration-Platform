from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.api.v1.router import api_router
from app.api.deps import engine, async_session
from app.config import settings
from app.core.redis_client import redis_health_check, close_redis
from app.core.auth_middleware import BearerAuthMiddleware
from app.models.task import Task
from app.services.agent_service import schedule_discovery_index_rebuild
from app.services.intent_service import fail_stale_parsing_intents
from sqlalchemy import inspect, select, text
from loguru import logger
import os
import traceback


REQUIRED_TABLES = {"agents", "projects", "intents", "tasks", "subtasks", "messages"}
# 关键列用于识别“表存在但结构过旧”的库
REQUIRED_COLUMNS = {
    "agents": {"base_url", "api_key_prefix", "last_error", "auth_token_enc"},
    "intents": {"semantic_context", "project_id", "owner_id"},
    "projects": {"owner_id"},
    "tasks": {"owner_id"},
}
EXPECTED_MIGRATION = "9b0c1d2e3f4a"


async def _check_schema() -> bool:
    """启动时检查迁移是否已执行；建表只由 Alembic 负责，避免两套结构来源。"""
    try:
        async with engine.connect() as conn:
            snapshot = await conn.run_sync(
                lambda sync_conn: {
                    "tables": set(inspect(sync_conn).get_table_names()),
                    "columns": {
                        t: {c["name"] for c in inspect(sync_conn).get_columns(t)}
                        for t in REQUIRED_TABLES
                        if t in inspect(sync_conn).get_table_names()
                    },
                }
            )
            version = None
            if "alembic_version" in snapshot["tables"]:
                result = await conn.execute(text("SELECT version_num FROM alembic_version"))
                version = result.scalar()
    except Exception as exc:
        logger.error(f"[Startup] 数据库连接失败: {exc}")
        return False

    missing = REQUIRED_TABLES - snapshot["tables"]
    if missing:
        logger.error(
            "[Startup] 数据库表结构缺失 "
            f"({', '.join(sorted(missing))})，请先执行: alembic upgrade head"
        )
        return False

    outdated = []
    for table, required in REQUIRED_COLUMNS.items():
        absent = required - snapshot["columns"].get(table, set())
        if absent:
            outdated.append(f"{table}.{','.join(sorted(absent))}")
    if outdated:
        logger.error(
            "[Startup] 数据库列缺失 "
            f"({'; '.join(outdated)})，请先执行: alembic upgrade head"
        )
        return False

    if version != EXPECTED_MIGRATION:
        logger.warning(
            f"[Startup] 当前迁移版本为 {version or '未记录'}，期望 {EXPECTED_MIGRATION}；"
            "请确认已执行 alembic upgrade head"
        )
    return True


def _worker_count() -> int:
    """推断当前部署的 worker 数；无法判断时按单进程处理。"""
    for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        raw = os.environ.get(key)
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                continue
    return 1


@asynccontextmanager
async def lifespan(app: FastAPI):
    schema_ready = await _check_schema()

    if schema_ready:
        # 启动恢复：上次进程退出时仍在 running 的任务不会再有人推进，标记为 failed。
        # 多 worker 部署下每个 worker 都会执行 lifespan，若直接全量标记会把其它
        # worker 正在推进的任务误判为失败，因此只在单进程部署时执行。
        if _worker_count() <= 1:
            async with async_session() as session:
                result = await session.execute(select(Task).where(Task.status == "running"))
                stale_tasks = result.scalars().all()
                for task in stale_tasks:
                    task.status = "failed"
                if stale_tasks:
                    await session.commit()
                    logger.warning(f"[Startup] 已将 {len(stale_tasks)} 个残留 running 任务标记为 failed")

        # 意图解析在请求内完成，进程中断时可能残留 parsing 状态
        try:
            fixed = await fail_stale_parsing_intents()
            if fixed:
                logger.warning(f"[Startup] 已将 {fixed} 个超时 parsing 意图标记为 failed")
        except Exception as e:
            logger.error(f"[Startup] 清理 parsing 意图失败: {e}")

        # Agent 语义发现索引在启动时后台重建一次
        schedule_discovery_index_rebuild()

    yield
    await close_redis()


app = FastAPI(title="IACP API", version="1.0.0", lifespan=lifespan)

_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(BearerAuthMiddleware)

app.include_router(api_router, prefix="/api/v1")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")
    # 不向客户端泄露内部异常细节（SQL、路径、堆栈信息等）
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误"},
    )


@app.get("/health")
async def health():
    redis_ok, redis_msg = await redis_health_check()
    return {
        "status": "ok",
        "redis": redis_msg,
    }
