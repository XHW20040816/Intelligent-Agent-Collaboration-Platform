"""
Redis 客户端模块 — 连接管理、发布订阅、分布式锁、限流、取消信号。

功能:
- 异步 Redis 连接池管理 (懒加载单例)
- 任务状态变更事件的发布/订阅 (为 WebSocket 实时推送做准备)
- 分布式锁 (基于 SET NX EX，防止任务重复执行)
- 跨进程限流计数 (登录/注册)
- 任务结果缓存 (TTL 自动过期)

多 worker 约束:
    Redis 不可达时，进程内 dict 兜底只在单进程下安全。
    WEB_CONCURRENCY > 1 时一律 fail-closed/fail-safe：
    - 拿不到锁 -> 拒绝执行（而不是让两个进程各跑一遍）
    - 读不到取消信号 -> 视为已取消（宁可停，不可跑取消的任务）
    - 限流后端不可用 -> 拒绝登录/注册请求
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import AsyncIterator

import redis.asyncio as aioredis
from loguru import logger

from app.config import get_worker_count, settings
from app.core.observability import log_swallowed

# Redis 不可用时的进程内降级状态，仅限单 worker 使用
_fallback_locks: dict[str, float] = {}
_local_cancellations: dict[str, float] = {}
_fallback_rate_limits: dict[str, tuple[int, float]] = {}  # key -> (count, bucket)


class RateLimitBackendUnavailable(RuntimeError):
    """多 worker 模式下 Redis 不可用，无法可靠计数，调用方应返回 503。"""


# ─── 连接池 (懒加载单例) ─────────────────────────────────────────────
# 业务池与 pubsub 池必须分离：pubsub.listen() 会长期独占连接，
# 若与锁/取消/限流共用一个池，几个 WebSocket 客户端就能占满连接，
# 导致 check_cancellation fail-safe 误判「所有任务已取消」、任务锁无法获取。
# 独立池后，即使订阅端异常，业务操作仍可正常工作。

_pool: aioredis.ConnectionPool | None = None
_pubsub_pool: aioredis.ConnectionPool | None = None
_pubsub: aioredis.client.PubSub | None = None


def _pool_kwargs() -> dict:
    return dict(
        decode_responses=True,
        # 显式使用 RESP2：redis-py 8.x 默认发 HELLO 3 走 RESP3，
        # 而 Redis 5.x（本地便携版）不支持 HELLO 命令；RESP2 全版本兼容。
        protocol=2,
    )


async def _get_pool() -> aioredis.ConnectionPool:
    """业务连接池：锁、取消信号、限流、缓存等短连接操作。"""
    global _pool
    if _pool is None:
        _pool = aioredis.ConnectionPool.from_url(
            settings.redis_url, max_connections=50, **_pool_kwargs()
        )
    return _pool


async def _get_pubsub_pool() -> aioredis.ConnectionPool:
    """订阅连接池：WebSocket 长连接专用，与业务池隔离。

    每个 WebSocket 连接需要 2 个订阅连接（任务频道 + 子任务频道），
    上限 400 对应约 200 个并发实时连接；超出后前端会退回轮询。
    """
    global _pubsub_pool
    if _pubsub_pool is None:
        _pubsub_pool = aioredis.ConnectionPool.from_url(
            settings.redis_url,
            max_connections=400,
            # 订阅是长连接：redis-py 默认 5 秒 socket 读超时会打断空闲订阅，
            # 导致角色同步循环每 5 秒误重连一次。连接超时仍保留 5 秒。
            socket_timeout=None,
            health_check_interval=30,
            **_pool_kwargs(),
        )
    return _pubsub_pool


async def get_redis() -> aioredis.Redis:
    """获取 Redis 客户端实例（业务池）。"""
    pool = await _get_pool()
    return aioredis.Redis(connection_pool=pool)


async def get_pubsub_redis() -> aioredis.Redis:
    """获取订阅专用 Redis 客户端（独立池，避免饿死业务操作）。"""
    pool = await _get_pubsub_pool()
    return aioredis.Redis(connection_pool=pool)


async def _close_quietly(obj) -> None:
    """关闭/断开 Redis 对象；只吞掉"事件循环已关闭"这一种预期错误。

    pytest-asyncio 每个用例一个事件循环，池绑定在上一个已关闭的循环时，
    disconnect 会在 proactor 层抛 RuntimeError。此时连接已不可用，继续
    清理只会让测试夹具在 setup 阶段整体报错。
    """
    if obj is None:
        return
    try:
        # redis-py 5 起 close() 已弃用，统一走 aclose()；连接对象另有 disconnect()，
        # 按能力顺序择一，既兼容老版本也覆盖只有 close() 的 PubSub。
        for method_name in ("aclose", "disconnect", "close"):
            method = getattr(obj, method_name, None)
            if method is not None:
                await method()
                break
    except RuntimeError as exc:
        if "Event loop is closed" not in str(exc):
            raise


async def close_redis():
    """关闭连接池，应用关闭时调用；可重复调用。"""
    global _pool, _pubsub_pool, _pubsub
    if _pubsub is not None:
        await _close_quietly(_pubsub)
        _pubsub = None
    if _pool is not None:
        await _close_quietly(_pool)
        _pool = None
    if _pubsub_pool is not None:
        await _close_quietly(_pubsub_pool)
        _pubsub_pool = None


# ─── 分布式锁 ─────────────────────────────────────────────────────────

async def acquire_lock(
    lock_name: str,
    ttl_seconds: int = 300,
    retry_times: int = 3,
    retry_delay: float = 0.5,
) -> str | None:
    """获取分布式锁。Redis 不可达时：多 worker 拒绝，单 worker 用进程内锁兜底。"""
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
        if get_effective_worker_count() > 1:
            logger.error(
                f"[Redis] 多 worker 模式下 Redis 不可用，拒绝获取锁 {lock_name}: {e}"
            )
            return None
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
    except Exception as e:
        # 旧实现异常时返回 True，会让调用方误以为锁已释放；
        # 实际锁要等 TTL 过期。返回 False 如实反映失败，由 TTL 兜底。
        logger.warning(f"[Redis] 释放锁失败 {lock_name}: {e}，锁将在 TTL 到期后自动释放")
        return False


async def force_release_lock(lock_name: str) -> bool:
    """强制删除锁（不校验持有者）。

    仅用于"执行者已确认死亡"的场景：执行锁 TTL 是 task_timeout+300（最长可达
    一小时），进程崩溃后残留的锁会阻止看门狗重新投递任务。心跳已确认不存在时
    锁必然是陈旧锁，可以安全强制清理。
    """
    try:
        r = await get_redis()
        await r.delete(f"lock:{lock_name}")
        return True
    except Exception as e:
        logger.warning(f"[Redis] 强制释放锁失败 {lock_name}: {e}")
        return False


# ─── 跨进程限流 ───────────────────────────────────────────────────────

def _rate_bucket(window_seconds: int) -> tuple[int, int]:
    now = int(time.time())
    return now // window_seconds, now


def _rate_key(key: str, bucket: int) -> str:
    return f"ratelimit:{key}:{bucket}"


async def rate_limit_count(key: str, window_seconds: int) -> int:
    """读取当前固定窗口内的计数（不递增）。

    Raises:
        RateLimitBackendUnavailable: 多 worker 且 Redis 不可达时抛出，
            调用方应返回 503，而不是放行请求。
    """
    bucket, _ = _rate_bucket(window_seconds)
    try:
        r = await get_redis()
        raw = await r.get(_rate_key(key, bucket))
        return int(raw or 0)
    except Exception as e:
        multi_worker = get_effective_worker_count() > 1
        if multi_worker and not settings.limits_fail_open_on_redis_error:
            raise RateLimitBackendUnavailable(
                f"多 worker 模式限流后端不可用: {e}"
            ) from e
        if multi_worker:
            logger.error(f"[Redis] DEGRADED MODE：限流读取降级为进程内计数: {e}")
        stored = _fallback_rate_limits.get(key)
        if stored and stored[1] == bucket:
            return stored[0]
        return 0


async def rate_limit_incr(key: str, window_seconds: int) -> None:
    """当前窗口计数 +1。"""
    bucket, now = _rate_bucket(window_seconds)
    try:
        r = await get_redis()
        redis_key = _rate_key(key, bucket)
        pipe = r.pipeline()
        await pipe.incr(redis_key)
        await pipe.expire(redis_key, window_seconds + 1)
        await pipe.execute()
    except Exception as e:
        multi_worker = get_effective_worker_count() > 1
        if multi_worker and not settings.limits_fail_open_on_redis_error:
            raise RateLimitBackendUnavailable(
                f"多 worker 模式限流后端不可用: {e}"
            ) from e
        if multi_worker:
            logger.error(f"[Redis] DEGRADED MODE：限流计数降级为进程内计数: {e}")
        count, old_bucket = _fallback_rate_limits.get(key, (0, bucket))
        if old_bucket != bucket:
            count = 0
        _fallback_rate_limits[key] = (count + 1, bucket)
        if len(_fallback_rate_limits) > 10000:
            _fallback_rate_limits.clear()


async def rate_limit_reset(key: str) -> None:
    """清空某个 key 的限流计数（登录成功后调用）。"""
    try:
        r = await get_redis()
        async for k in r.scan_iter(match=f"ratelimit:{key}:*"):
            await r.delete(k)
    except Exception:
        # 清理失败无害：计数会在窗口结束后自动过期；
        # 多 worker 下不抛异常，避免登录成功反而被 503 打断。
        _fallback_rate_limits.pop(key, None)
        _fallback_sliding.pop(key, None)


# ─── 滑动窗口限流 ─────────────────────────────────────────────────────
# 固定窗口在边界处有 2 倍突刺：窗口尾部的 N 次 + 下一窗口头部的 N 次。
# 滑动窗口记录每次提交的时间戳，任意连续 window 秒内最多 limit 次。

_fallback_sliding: dict[str, deque] = {}


async def rate_limit_sliding_count(key: str, window_seconds: int) -> int:
    """统计 (now-window, now] 内的提交次数（不含本次）。

    Raises:
        RateLimitBackendUnavailable: 多 worker 且 Redis 不可达时抛出。
    """
    now = time.time()
    try:
        r = await get_redis()
        redis_key = f"ratelimit:sw:{key}"
        await r.zremrangebyscore(redis_key, "-inf", f"({now - window_seconds}")
        return int(await r.zcard(redis_key))
    except Exception as e:
        multi_worker = get_effective_worker_count() > 1
        if multi_worker and not settings.limits_fail_open_on_redis_error:
            raise RateLimitBackendUnavailable(
                f"多 worker 模式限流后端不可用: {e}"
            ) from e
        if multi_worker:
            logger.error(f"[Redis] DEGRADED MODE：滑动窗口读取降级为进程内计数: {e}")
        hits = _fallback_sliding.get(key)
        if not hits:
            return 0
        cutoff = now - window_seconds
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return len(hits)


async def rate_limit_sliding_hit(key: str, window_seconds: int) -> None:
    """记录一次提交时间戳。"""
    now = time.time()
    try:
        r = await get_redis()
        redis_key = f"ratelimit:sw:{key}"
        pipe = r.pipeline()
        pipe.zadd(redis_key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
        # TTL 比窗口稍长即可：老条目在 count 时已按分数剪掉
        pipe.expire(redis_key, window_seconds + 10)
        await pipe.execute()
    except Exception as e:
        multi_worker = get_effective_worker_count() > 1
        if multi_worker and not settings.limits_fail_open_on_redis_error:
            raise RateLimitBackendUnavailable(
                f"多 worker 模式限流后端不可用: {e}"
            ) from e
        if multi_worker:
            logger.error(f"[Redis] DEGRADED MODE：滑动窗口写入降级为进程内计数: {e}")
        hits = _fallback_sliding.setdefault(key, deque())
        hits.append(now)
        if len(_fallback_sliding) > 10000:
            _fallback_sliding.clear()


# ─── 发布订阅 ─────────────────────────────────────────────────────────

# 频道名称常量
CHANNEL_TASK_STATUS = "iacp:task:status"
CHANNEL_SUBTASK_STATUS = "iacp:subtask:status"
# 子任务生成过程流式增量（Agent /task/stream → 编排器 → WS）
CHANNEL_SUBTASK_STREAM = "iacp:subtask:stream"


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
        logger.debug(f"[Redis] 发布事件失败 (channel={channel})")
        return -1


_STATE_VERSION_TTL_SECONDS = 7 * 24 * 3600


async def _next_state_version(task_id: str) -> int:
    """为 Flash 事件生成单调递增的 state_version。

    Flash 没有 Pro 的 Checkpoint/Outbox 版本事务，之前固定发 0，前端按版本
    丢旧消息的逻辑对 Flash 实际失效（乱序消息会覆盖新状态）。这里用 Redis
    INCR 生成任务级单调计数；Redis 不可用时回退 0，保持旧行为不阻断执行。
    """
    try:
        r = await get_redis()
        key = f"iacp:statever:{task_id}"
        value = await r.incr(key)
        await r.expire(key, _STATE_VERSION_TTL_SECONDS)
        return int(value)
    except Exception:
        return 0


async def publish_task_status(
    task_id: str,
    status: str,
    extra: dict | None = None,
) -> int:
    """发布任务状态变更事件。

    统一消息契约：Flash 原版事件也携带 event_id / runtime_profile /
    state_version / occurred_at，前端按 event_id 去重、按 state_version 丢弃
    旧状态。Pro 事件由 Notification Worker 显式传 state_version；Flash 事件
    缺省时用 Redis 计数生成单调版本。
    """
    extra = extra or {}
    state_version = (
        int(extra["state_version"])
        if "state_version" in extra
        else await _next_state_version(task_id)
    )
    event = {
        "event_id": uuid.uuid4().hex,
        "task_id": task_id,
        "status": status,
        "runtime_profile": "flash",
        "state_version": state_version,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    event.update(extra)
    return await publish_event(CHANNEL_TASK_STATUS, event)


async def publish_subtask_status(
    task_id: str,
    subtask_id: str,
    status: str,
    extra: dict | None = None,
) -> int:
    """发布子任务状态变更事件（字段契约与任务状态一致）。"""
    extra = extra or {}
    state_version = (
        int(extra["state_version"])
        if "state_version" in extra
        else await _next_state_version(task_id)
    )
    event = {
        "event_id": uuid.uuid4().hex,
        "task_id": task_id,
        "subtask_id": subtask_id,
        "status": status,
        "runtime_profile": "flash",
        "state_version": state_version,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    event.update(extra)
    return await publish_event(CHANNEL_SUBTASK_STATUS, event)


async def publish_subtask_stream(
    task_id: str,
    subtask_id: str,
    delta: str,
) -> int:
    """发布子任务生成过程的流式文本增量。"""
    return await publish_event(CHANNEL_SUBTASK_STREAM, {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "delta": delta,
    })


async def subscribe_channel(channel: str) -> AsyncIterator[dict]:
    """订阅指定频道，返回异步迭代器（使用独立 pubsub 池）。"""
    r = await get_pubsub_redis()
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
    """检查 Redis 连通性。"""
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
        # setex 在 redis-py 5 已弃用，等价写法是带 ex 的 set
        await r.set(key, "1", ex=ttl_seconds)
        _local_cancellations[task_id] = time.time() + ttl_seconds
        return True
    except Exception:
        if get_effective_worker_count() > 1:
            logger.error(
                f"[Redis] 多 worker 模式下无法广播取消信号 (task={task_id})，"
                "其它 worker 可能感知不到"
            )
            return False
        _local_cancellations[task_id] = time.time() + ttl_seconds
        logger.warning(f"[Redis] 无法发送取消信号，已写入进程内降级标记 (task={task_id})")
        return False


async def check_cancellation(task_id: str) -> bool:
    """检查任务是否已被取消。

    多 worker 且 Redis 不可用时返回 True（fail-safe：宁可停止执行，
    也不能让已取消任务在其它 worker 上继续跑）。
    """
    try:
        r = await get_redis()
        key = f"{CANCEL_NAMESPACE}:{task_id}"
        return await r.exists(key) > 0
    except Exception:
        if get_effective_worker_count() > 1:
            logger.error(
                f"[Redis] 多 worker 模式下无法检查取消信号 (task={task_id})，"
                "按已取消处理"
            )
            return True
        expires = _local_cancellations.get(task_id, 0)
        cancelled = expires > time.time()
        if not cancelled:
            logger.warning(f"[Redis] 无法检查取消信号 (task={task_id})")
        return cancelled


async def clear_cancellation(task_id: str) -> None:
    """清除任务取消信号。"""
    try:
        r = await get_redis()
        await r.delete(f"{CANCEL_NAMESPACE}:{task_id}")
    except Exception as exc:
        log_swallowed(__name__, "clear_cancellation", exc, level="warning")
    finally:
        _local_cancellations.pop(task_id, None)


# ─── worker 注册表（多进程检测）───────────────────────────────────────
# 只依赖 WEB_CONCURRENCY 判断 worker 数并不可靠：`uvicorn --workers 4` 和
# gunicorn 都不会自动注入该环境变量，进程内降级逻辑（锁/限流/取消信号）会被
# 误启用，多个进程各跑一遍同一任务。这里用 Redis 注册表做运行期兜底探测，
# 由 lifespan 中的后台任务周期性刷新。

WORKER_PREFIX = "iacp:worker:"
WORKER_TTL = 90
_runtime_worker_count = 1


def get_effective_worker_count() -> int:
    """返回实际 worker 数：环境变量与运行期探测取较大值。"""
    return max(get_worker_count(), _runtime_worker_count)


async def refresh_worker_registry(ttl: int = WORKER_TTL) -> int:
    """注册当前进程并统计活跃 worker 数。"""
    global _runtime_worker_count
    try:
        r = await get_redis()
        await r.set(f"{WORKER_PREFIX}{os.getpid()}", "1", ex=ttl)
        count = 0
        async for _ in r.scan_iter(match=f"{WORKER_PREFIX}*", count=200):
            count += 1
        # 环境变量声明了更多 worker 时以它为准（注册表可能还没等到其它进程注册）
        _runtime_worker_count = max(get_worker_count(), count, 1)
    except Exception:
        # Redis 不可用时保持上次判定，不清零（避免抖动把多进程误判回单进程）
        _runtime_worker_count = max(_runtime_worker_count, get_worker_count(), 1)
        logger.debug("[Redis] worker 注册表不可用，沿用上次的 worker 数判定")
    return _runtime_worker_count


async def unregister_worker() -> None:
    """进程退出时移除注册，缩短其它 worker 的误判窗口。"""
    try:
        r = await get_redis()
        await r.delete(f"{WORKER_PREFIX}{os.getpid()}")
    except Exception as exc:
        log_swallowed(__name__, "unregister_worker", exc, level="warning")


# ─── 任务执行心跳 ─────────────────────────────────────────────────────
# 用于识别"执行者已死"的孤儿任务：执行引擎在运行期周期性续期，
# 进程崩溃后 key 在 TTL 内消失，看门狗据此把任务收敛为 failed，
# 不必等执行锁（task_timeout+300s）过期。

TASK_HB_NAMESPACE = "iacp:task:hb"
TASK_HB_TTL = 120


async def touch_task_heartbeat(task_id: str, ttl_seconds: int = TASK_HB_TTL) -> bool:
    """续期任务执行心跳；Redis 不可用时返回 False（不影响任务本身）。"""
    try:
        r = await get_redis()
        await r.set(f"{TASK_HB_NAMESPACE}:{task_id}", "1", ex=ttl_seconds)
        return True
    except Exception:
        return False


async def task_heartbeat_alive(task_id: str) -> bool | None:
    """检查任务执行心跳。

    Returns:
        True  — 有心跳，执行者存活
        False — 无心跳，执行者已崩溃/退出
        None  — Redis 不可用，无法判断（调用方应跳过回收）
    """
    try:
        r = await get_redis()
        return await r.exists(f"{TASK_HB_NAMESPACE}:{task_id}") > 0
    except Exception:
        return None


async def clear_task_heartbeat(task_id: str) -> None:
    try:
        r = await get_redis()
        await r.delete(f"{TASK_HB_NAMESPACE}:{task_id}")
    except Exception as exc:
        log_swallowed(__name__, "clear_task_heartbeat", exc, level="warning")


# ─── Flash 执行队列（DB 行是事实源，Redis 只做低延迟通知） ─────────────

async def push_flash_task(task_id: str) -> bool:
    """把已认领的 Flash 任务放入待执行队列；Redis 不可用时返回 False。"""
    try:
        r = await get_redis()
        await r.lpush(settings.flash_queue_key, task_id)
        return True
    except Exception as e:
        logger.warning(f"[FlashQueue] 入队失败（Worker 将回退 DB 轮询）: {e}")
        return False


async def pop_flash_task(timeout: float = 2.0) -> str | None:
    """阻塞式取一个 Flash 任务；超时返回 None。"""
    try:
        r = await get_redis()
        item = await r.brpop(settings.flash_queue_key, timeout=timeout)
        if not item:
            return None
        return item[1]
    except Exception:
        return None


async def flash_queue_depth() -> int:
    try:
        r = await get_redis()
        return int(await r.llen(settings.flash_queue_key))
    except Exception:
        return 0
