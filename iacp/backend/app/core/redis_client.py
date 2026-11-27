"""
Redis 客户端模块 — 连接管理、发布订阅、分布式锁。

功能:
- 异步 Redis 连接池管理 (懒加载单例)
- 任务状态变更事件的发布/订阅 (为 WebSocket 实时推送做准备)
- 分布式锁 (基于 SET NX EX，防止任务重复执行)
- 任务结果缓存 (TTL 自动过期)
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import AsyncIterator

import redis.asyncio as aioredis
from loguru import logger

from app.config import settings

# Redis 不可用时的进程内降级状态，保证单机仍能工作
_fallback_locks: dict[str, float] = {}
_local_cancellations: dict[str, float] = {}

# ─── 连接池 (懒加载单例) ─────────────────────────────────────────────

_pool: aioredis.ConnectionPool | None = None
_pubsub: aioredis.client.PubSub | None = None


async def _get_pool() -> aioredis.ConnectionPool:
    global _pool
    if _pool is None:
        _pool = aioredis.ConnectionPool.from_url(
            settings.redis_url,
            max_connections=10,
            decode_responses=True,
        )
    return _pool


async def get_redis() -> aioredis.Redis:
    """获取 Redis 客户端实例。"""
    pool = await _get_pool()
    return aioredis.Redis(connection_pool=pool)


async def close_redis():
    """关闭连接池，应用关闭时调用。"""
    global _pool, _pubsub
    if _pubsub is not None:
        await _pubsub.close()
        _pubsub = None
    if _pool is not None:
        await _pool.disconnect()
        _pool = None


# ─── 分布式锁 ─────────────────────────────────────────────────────────

async def acquire_lock(
    lock_name: str,
    ttl_seconds: int = 300,
    retry_times: int = 3,
    retry_delay: float = 0.5,
) -> str | None:
    """获取分布式锁。Redis 不可达时降级为进程内锁。"""
    lock_token = str(uuid.uuid4())
    key = f"lock:{lock_name}"

    try:
        r = await get_redis()
        for _ in range(retry_times + 1):
            acquired = await r.set(key, lock_token, nx=True, ex=ttl_seconds)
            if acquired:
                return lock_token
            await asyncio.sleep(retry_delay)
        return None
    except Exception as e:
        # 真正会抛异常的是 set / 连接操作，这里用进程内锁兜底，避免同一任务重复执行
        now = time.time()
        expires = _fallback_locks.get(lock_name, 0)
        if expires > now:
            return None
        _fallback_locks[lock_name] = now + ttl_seconds
        logger.warning(f"[Redis] 获取锁失败，降级为进程内锁 {lock_name}: {e}")
        return "fallback-no-redis"


async def release_lock(lock_name: str, lock_token: str) -> bool:
    """释放分布式锁。"""
    if lock_token == "fallback-no-redis":
        _fallback_locks.pop(lock_name, None)
        return True
    try:
        r = await get_redis()
        script = """
        if redis.call("GET", KEYS[1]) == ARGV[1] then
            return redis.call("DEL", KEYS[1])
        else
            return 0
        end
        """
        result = await r.eval(script, 1, f"lock:{lock_name}", lock_token)
        return result == 1
    except Exception:
        return True


# ─── 发布订阅 ─────────────────────────────────────────────────────────

# 频道名称常量
CHANNEL_TASK_STATUS = "iacp:task:status"
CHANNEL_SUBTASK_STATUS = "iacp:subtask:status"


async def publish_event(channel: str, event: dict) -> int:
    """发布事件到指定频道。

    Returns:
        收到消息的订阅者数量。Redis 不可达时返回 -1 并记录日志。
    """
    try:
        r = await get_redis()
        message = json.dumps(event, ensure_ascii=False, default=str)
        return await r.publish(channel, message)
    except Exception:
        from loguru import logger
        logger.debug(f"[Redis] 发布事件失败 (channel={channel})")
        return -1


async def publish_task_status(
    task_id: str,
    status: str,
    extra: dict | None = None,
) -> int:
    """发布任务状态变更事件。

    Args:
        task_id: 任务 ID
        status: 新状态
        extra: 附加信息
    """
    event = {"task_id": task_id, "status": status}
    if extra:
        event.update(extra)
    return await publish_event(CHANNEL_TASK_STATUS, event)


async def publish_subtask_status(
    task_id: str,
    subtask_id: str,
    status: str,
    extra: dict | None = None,
) -> int:
    """发布子任务状态变更事件。

    Args:
        task_id: 所属任务 ID
        subtask_id: 子任务 ID
        status: 新状态
        extra: 附加信息
    """
    event = {"task_id": task_id, "subtask_id": subtask_id, "status": status}
    if extra:
        event.update(extra)
    return await publish_event(CHANNEL_SUBTASK_STATUS, event)


async def subscribe_channel(channel: str) -> AsyncIterator[dict]:
    """订阅指定频道，返回异步迭代器。

    使用方式:
        async for event in subscribe_channel(CHANNEL_TASK_STATUS):
            print(event)
    """
    r = await get_redis()
    pubsub = r.pubsub()
    await pubsub.subscribe(channel)
    try:
        async for message in pubsub.listen():
            if message["type"] == "message":
                yield json.loads(message["data"])
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.close()


# ─── 健康检查 ─────────────────────────────────────────────────────────

async def redis_health_check() -> tuple[bool, str]:
    """检查 Redis 连通性。

    Returns:
        (是否健康, 状态信息)
    """
    try:
        r = await get_redis()
        await r.ping()
        return True, "connected"
    except Exception as e:
        return False, f"disconnected: {e}"


# ─── 任务取消信号 ─────────────────────────────────────────────────────

CANCEL_NAMESPACE = "iacp:cancel"


async def signal_cancel(task_id: str, ttl_seconds: int = 3600) -> bool:
    """发送任务取消信号。"""
    try:
        r = await get_redis()
        key = f"{CANCEL_NAMESPACE}:{task_id}"
        await r.setex(key, ttl_seconds, "1")
        _local_cancellations[task_id] = time.time() + ttl_seconds
        return True
    except Exception:
        # Redis 不可用时至少让同进程内的执行引擎感知取消
        _local_cancellations[task_id] = time.time() + ttl_seconds
        logger.warning(f"[Redis] 无法发送取消信号，已写入进程内降级标记 (task={task_id})")
        return False


async def check_cancellation(task_id: str) -> bool:
    """检查任务是否已被取消。

    执行引擎应在以下时机调用:
    - 每层子任务开始前
    - 每个子任务开始前

    Args:
        task_id: 任务 ID

    Returns:
        True 表示任务已被取消
    """
    try:
        r = await get_redis()
        key = f"{CANCEL_NAMESPACE}:{task_id}"
        return await r.exists(key) > 0
    except Exception:
        expires = _local_cancellations.get(task_id, 0)
        cancelled = expires > time.time()
        if not cancelled:
            logger.warning(f"[Redis] 无法检查取消信号 (task={task_id})")
        return cancelled


async def clear_cancellation(task_id: str) -> None:
    """清除任务取消信号。

    Args:
        task_id: 任务 ID
    """
    try:
        r = await get_redis()
        await r.delete(f"{CANCEL_NAMESPACE}:{task_id}")
    except Exception:
        pass
    finally:
        _local_cancellations.pop(task_id, None)
