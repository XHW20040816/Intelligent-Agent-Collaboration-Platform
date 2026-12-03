import os
from typing import Optional

from fastapi import HTTPException, Request
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.core.redis_client import redis_health_check


# 连接池显式配置：
# - pool_pre_ping：云数据库/中间件会掐掉空闲连接，不探活的话空闲一段时间后的
#   第一个请求会直接抛 InterfaceError/ConnectionDoesNotExist（500）；
# - pool_recycle：避免连接寿命超过服务端 wait_timeout 后被单向关闭；
# - pool_timeout：池耗尽时快速失败，而不是让请求线程无限挂起。
# SQLite（测试/本地）不支持这些池参数，只在网络型数据库上启用。
def _build_engine_kwargs(url: str) -> dict:
    kwargs: dict = {"echo": False}
    if url.startswith("sqlite"):
        return kwargs
    kwargs.update(
        # 默认 8+12=20/worker；4 worker 共 80，低于 PostgreSQL 默认 max_connections=100
        pool_size=int(os.environ.get("DB_POOL_SIZE", "8")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "12")),
        pool_timeout=float(os.environ.get("DB_POOL_TIMEOUT", "30")),
        pool_recycle=int(os.environ.get("DB_POOL_RECYCLE", "1800")),
        pool_pre_ping=True,
    )
    return kwargs


engine = create_async_engine(
    settings.database_url, **_build_engine_kwargs(settings.database_url)
)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db():
    async with async_session() as session:
        yield session


async def check_system_health() -> dict:
    database_ok = False
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        database_ok = True
    except Exception as exc:
        logger.error(f"[Health] 数据库连接失败: {exc}")

    redis_ok, redis_msg = await redis_health_check()
    # 归档存储：local（NAS/本地盘）或 OSS；探测失败只降级，不影响接口本身
    try:
        from app.services.storage import storage_health

        storage = storage_health()
    except Exception as exc:  # pragma: no cover - 观测信息
        logger.debug(f"[Health] 读取存储状态失败: {exc}")
        storage = {"backend": "unknown", "ok": False, "detail": str(exc)}
    storage_ok = bool(storage.get("ok", storage.get("writable", False)))
    # 并发占用：任务"明明在跑却没进展"时，先看是排队等槽位还是真的卡住
    try:
        from app.core.concurrency import snapshot as _concurrency_snapshot

        concurrency = _concurrency_snapshot()
    except Exception as exc:  # pragma: no cover - 观测信息不该影响健康判定
        logger.debug(f"[Health] 读取并发占用失败: {exc}")
        concurrency = {}
    return {
        "status": "ok" if database_ok and redis_ok and storage_ok else "degraded",
        "database": "connected" if database_ok else "disconnected",
        "redis": redis_msg,
        "storage": storage,
        "concurrency": concurrency,
    }


def get_current_user(request: Request) -> Optional[dict]:
    """从 request.state 获取当前认证用户信息。匿名返回 None。"""
    return getattr(request.state, "user", None)


def require_user(request: Request) -> dict:
    """要求已登录（中间件已拦截匿名请求，这里做兜底）。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="需要认证")
    return user


def is_admin(user: dict | None) -> bool:
    return bool(user and user.get("role") == "admin")


def can_access_owned(owner_id: str | None, user: dict) -> bool:
    """资源访问判定：管理员可访问全部；普通用户仅能访问自己的资源。

    owner_id 为空的历史数据仅管理员可见，避免多用户后旧数据被越权访问。
    """
    if is_admin(user):
        return True
    return bool(owner_id) and owner_id == user.get("id")


def owner_query_filter(model, user: dict):
    """列表查询的 owner 过滤条件；管理员返回 None（不过滤）。"""
    if is_admin(user):
        return None
    return model.owner_id == user.get("id")


def require_admin(request: Request) -> dict:
    """要求管理员角色，否则返回 403。"""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="需要认证")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def require_permission(permission: str):
    """按角色-权限矩阵做路由级兜底校验（中间件已按路径拦截一次）。"""
    from app.core.permissions import has_permission

    def _dep(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(status_code=401, detail="需要认证")
        if not has_permission(user.get("role"), permission):
            raise HTTPException(status_code=403, detail=f"缺少权限: {permission}")
        return user

    return _dep
