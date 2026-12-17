"""统计类读取的缓存层：把聚合查询的重复计算挡在 Redis 前面。

口径说明（必须写清，避免"缓存命中"被当成"数据实时"）：
- 只缓存**只读聚合**（/ops/metrics、用量汇总），且 TTL 由调用方给定；
- Redis 不可用时**直接回源**并返回，不让缓存故障升级成接口故障；
- 缓存键里带 TTL 桶（``bucket``），同一桶内命中同一份结果，跨桶自然失效，
  不依赖主动删除，也就不会出现"删了没删干净"的脏读。
"""
from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

from app.core.observability import log_swallowed

CACHE_PREFIX = "stats:cache:"


def cache_key(name: str, bucket: int) -> str:
    return f"{CACHE_PREFIX}{name}:{bucket}"


def time_bucket(ttl_seconds: int, now: float | None = None) -> int:
    """把当前时间切成 ``ttl`` 宽的桶；ttl<=0 时返回 0（表示"不缓存"）。"""
    ttl = int(ttl_seconds or 0)
    if ttl <= 0:
        return 0
    return int((now if now is not None else time.time()) // ttl)


async def get_json(redis, key: str) -> Any | None:
    """读缓存；不存在或 Redis 故障都返回 None（由调用方回源）。"""
    try:
        raw = await redis.get(key)
    except Exception as exc:  # noqa: BLE001 - 缓存故障降级为回源
        log_swallowed(__name__, "cache_get", exc, level="debug")
        return None
    if raw is None:
        return None
    text = raw.decode() if isinstance(raw, bytes) else str(raw)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        # 脏值当未命中处理：不因为一条坏缓存让整条统计链路 500
        log_swallowed(__name__, "cache_decode", exc, level="debug")
        return None


async def set_json(redis, key: str, value: Any, ttl_seconds: int) -> bool:
    """写缓存；失败返回 False（不抛）。"""
    if int(ttl_seconds or 0) <= 0:
        return False
    try:
        await redis.set(
            key,
            json.dumps(value, ensure_ascii=False, default=str),
            ex=int(ttl_seconds),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "cache_set", exc, level="debug")
        return False


async def cached_json(
    redis,
    name: str,
    ttl_seconds: int,
    producer: Callable[[], Awaitable[Any]],
    now: float | None = None,
) -> Any:
    """命中则返回缓存，否则执行 ``producer`` 并写回。

    ``redis`` 为 None 或 ``ttl_seconds<=0`` 时等价于直接调用 producer —— 缓存是
    可选项，默认关闭，避免本地/测试环境被陈旧数据干扰。
    """
    if redis is None or int(ttl_seconds or 0) <= 0:
        return await producer()
    key = cache_key(name, time_bucket(ttl_seconds, now))
    cached = await get_json(redis, key)
    if cached is not None:
        return cached
    fresh = await producer()
    await set_json(redis, key, fresh, ttl_seconds)
    return fresh


async def invalidate(redis, *names: str) -> int:
    """按前缀清理（用于预算/规则变更后立刻生效）；返回删除条数。"""
    if redis is None:
        return 0
    removed = 0
    try:
        for name in names:
            async for key in redis.scan_iter(match=f"{CACHE_PREFIX}{name}:*"):
                await redis.delete(key)
                removed += 1
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "cache_invalidate", exc, level="debug")
        return removed
    return removed
