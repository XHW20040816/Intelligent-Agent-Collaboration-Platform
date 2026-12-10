from typing import Optional

from fastapi import HTTPException, Request
from loguru import logger
from sqlalchemy import text

from app.config import settings
from app.core.redis_client import redis_health_check

# 本模块内部使用（get_db / check_system_health）；外部引用方请直接从 app.db 导入
from app.db import async_session, engine  # noqa: E402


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
    # 图投影是可选的只读派生索引，三态如实上报：
    # disabled（生产默认）/ in-cluster（社区版单副本）/ managed（托管实例）。
    # 关闭态不参与就绪判定，避免"没买 Neo4j"被误判成服务不健康。
    graph = (
        "disabled"
        if not settings.neo4j_enabled
        else ("managed" if settings.neo4j_managed else "in-cluster")
    )
    return {
        "status": "ok" if database_ok and redis_ok and storage_ok else "degraded",
        "database": "connected" if database_ok else "disconnected",
        "redis": redis_msg,
        "storage": storage,
        "concurrency": concurrency,
        "graph": graph,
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

    # 标记：启动自检（permissions.unguarded_write_routes）据此识别"这条路由
    # 已在函数级声明了权限要求"，从而不把它算成未登记的默认放行接口。
    _dep.required_permission = permission  # type: ignore[attr-defined]
    return _dep


# require_admin 等价于"路由级要求管理员"，同样打标记供自检识别
require_admin.required_permission = "admin"  # type: ignore[attr-defined]
