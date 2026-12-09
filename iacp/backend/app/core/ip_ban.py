"""IP 封禁（入侵检测基础层）：登录失败计数达到阈值后按 IP 整体封禁。

与 auth_service 的 IP 失败限流的区别：限流只在登录请求内生效、窗口短；
封禁跨所有认证入口生效、窗口长，并在成功攻击被限流后仍能把来源 IP
挡在门外。计数与封禁状态都存 Redis，多 worker 共享。
"""
from __future__ import annotations

from app.config import settings
from app.core.observability import log_swallowed
from app.core.redis_client import get_redis

BAN_KEY_PREFIX = "ipban:"
FAIL_KEY_PREFIX = "ipban:fail:"


async def record_failure(ip: str) -> int:
    """累加失败计数，达到阈值时写入封禁键。返回当前失败次数。"""
    if not ip:
        return 0
    try:
        redis = await get_redis()
        key = FAIL_KEY_PREFIX + ip
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, settings.ip_ban_window_seconds)
        if count >= settings.ip_ban_threshold:
            await redis.set(
                BAN_KEY_PREFIX + ip, "1", ex=settings.ip_ban_seconds
            )
            await redis.delete(key)
        return int(count)
    except Exception:
        # 封禁是增强层，Redis 不可用时不能把正常登录也挡掉
        return 0


async def is_banned(ip: str) -> bool:
    try:
        redis = await get_redis()
        return bool(await redis.exists(BAN_KEY_PREFIX + ip))
    except Exception:
        # 状态不可读时按未封禁处理，限流层仍然兜底
        return False


async def clear(ip: str) -> None:
    try:
        redis = await get_redis()
        await redis.delete(BAN_KEY_PREFIX + ip, FAIL_KEY_PREFIX + ip)
    except Exception as exc:
        log_swallowed(__name__, "clear", exc, level="warning")
