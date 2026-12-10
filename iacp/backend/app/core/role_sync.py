"""自定义角色跨 worker 同步。

角色表在管理员修改后，写入进程刷新本地缓存并广播一次；其他 worker 收到
消息后从数据库重载，避免“改完只有当前进程生效、其余进程仍用旧权限”。
单 worker 时广播失败只会降级为本地刷新，不影响主流程。
"""
from __future__ import annotations

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions
from app.core.observability import log_swallowed
from app.core.redis_client import _close_quietly, get_pubsub_redis, get_redis
from app.db import async_session

CHANNEL = "iacp:roles:changed"


async def load_roles(db: AsyncSession) -> None:
    """从数据库加载自定义角色并应用到进程内权限注册表。"""
    from app.models.role import Role

    rows = (await db.execute(select(Role))).scalars().all()
    permissions.apply_custom_roles(
        [{"name": r.name, "label": r.label, "permissions": r.permissions} for r in rows]
    )


async def publish_roles_changed() -> None:
    try:
        redis = await get_redis()
        await redis.publish(CHANNEL, "reload")
    except Exception as exc:
        logger.debug(f"[Roles] 广播角色变更失败（单 worker 可忽略）: {exc}")


async def role_sync_loop() -> None:
    """常驻订阅：收到 reload 后调用 load_roles 重载进程缓存。"""
    while True:
        pubsub = None
        try:
            redis = await get_pubsub_redis()
            pubsub = redis.pubsub()
            await pubsub.subscribe(CHANNEL)
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                try:
                    async with async_session() as db:
                        await load_roles(db)
                except Exception as exc:
                    logger.error(f"[Roles] 收到广播但重载失败: {exc}")
        except Exception as exc:
            logger.warning(f"[Roles] 订阅中断，5 秒后重连: {exc}")
            import asyncio

            await asyncio.sleep(5)
        finally:
            if pubsub is not None:
                try:
                    # 统一走 redis_client 的清理函数：优先 aclose()（redis-py 5 已弃用 close）
                    await _close_quietly(pubsub)
                except Exception as exc:
                    log_swallowed(__name__, "role_sync_loop", exc, level="warning")
