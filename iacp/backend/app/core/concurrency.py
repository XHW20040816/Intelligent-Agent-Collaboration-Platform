"""执行并发闸门：限制同时在跑的任务/子任务数，保护数据库连接池与下游模型。

为什么需要：
    `execute_task` 对每一层子任务是无上限的 `asyncio.gather`，而每个子任务
    会开独立 session 并长期占用连接（自身查询、心跳、技能加载、证据入库）。
    单任务只有几个节点时看不出来，但多个任务并发（多用户 / 连续点击）+ 每层
    多节点时，协程数没有任何上限，DB 池（DB_POOL_SIZE + DB_MAX_OVERFLOW）
    很快排队到 `pool_timeout` 抛 QueuePool 超时，任务最终以"数据库连接超时"
    这种与真实原因无关的报错失败。

两级闸门（都是单进程内的）：
    - 任务级：同时推进的任务数          CONCURRENCY_MAX_TASKS     默认 4
    - 子任务级：同时执行的子任务数      CONCURRENCY_MAX_SUBTASKS  默认 8
    - 证据索引：同时编码的 embedding 数 CONCURRENCY_MAX_EVIDENCE  默认 2

关键约束：**先拿槽位，再开 session**。如果排队者已经握着数据库连接，闸门就
只是把"池耗尽"换成了"闸门前排队"，毫无意义。

多 worker 部署下每个进程各自持有一份配额，总并发 ≈ worker 数 × 单进程上限。
需要更严格的全局上限时设置 CONCURRENCY_GLOBAL_SUBTASKS：用一个 Redis 有序
集合做租约信号量（分数 = 租约到期时间），进程崩溃时租约自然过期回收，不会
像纯计数器那样永久泄漏配额。拿不到 Redis 时降级为仅本地闸门（限流器不该
成为单点故障，宁可放宽并发也不能把任务全判失败）。
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from typing import Awaitable, Callable, Optional

from loguru import logger

from app.config import settings

# 排队期间每隔多久打一次日志 / 续一次任务心跳（任务心跳 TTL 是 120s）
WAIT_TICK_SECONDS = 15.0


class ConcurrencyWaitTimeout(asyncio.TimeoutError):
    """排队超过 concurrency_wait_timeout 仍未拿到槽位（系统繁忙）。

    继承 TimeoutError 是为了让调用方可以按"超时"统一处理；注意捕获顺序，
    它必须排在 asyncio.TimeoutError 之前。
    """


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fmt_seconds(value: float) -> str:
    """0.3 → '0.3s'，15.0 → '15s'（排队日志里小数值不该被 round 成 0s）。"""
    return f"{value:.1f}s" if value < 10 else f"{value:.0f}s"


# ─── 进程内闸门 ──────────────────────────────────────────────────────


class LocalGate:
    """基于 asyncio.Semaphore 的进程内并发闸门。

    信号量按事件循环隔离：测试（以及任何 `asyncio.run()` 重复调用的场景）会
    每次新建事件循环，跨循环复用同一个 Semaphore 会抛 "bound to a different
    event loop"，所以检测到 loop 变化就重建。
    """

    def __init__(self, name: str, limit: int):
        self.name = name
        self.limit = max(1, int(limit))
        self._sem: Optional[asyncio.Semaphore] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 观测指标
        self.in_flight = 0
        self.waiting = 0
        self.peak = 0
        self.admitted = 0
        self.rejected = 0
        self.max_wait = 0.0

    # ── 内部 ──
    def _semaphore(self) -> asyncio.Semaphore:
        try:
            loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 只在同步上下文被误用时发生
            loop = None
        if self._sem is None or (loop is not None and self._loop is not loop):
            self._sem = asyncio.Semaphore(self.limit)
            self._loop = loop
            self.in_flight = 0
            self.waiting = 0
        return self._sem

    async def acquire(
        self,
        timeout: float | None = None,
        on_wait: Optional[Callable[[], Awaitable[None]]] = None,
        tick: float = WAIT_TICK_SECONDS,
    ) -> None:
        """拿槽位；排队超过 timeout 抛 ConcurrencyWaitTimeout。

        on_wait 在排队期间按 tick 周期回调（用于续任务心跳）。分片等待而不是
        一次性 wait_for 的目的就是既能打日志/保活，又不会被看门狗误判孤儿。
        """
        sem = self._semaphore()
        start = time.monotonic()
        deadline = None if timeout is None else start + timeout
        self.waiting += 1
        pending = asyncio.ensure_future(sem.acquire())
        # 是否真的拿到了槽位。shield 让 sem.acquire() 在 wait_for 超时后继续存活，
        # 所以"超时"不等于"没拿到"——这两者混淆会漏掉一次 release，
        # 闸门每漏一次就少一个名额，最终所有任务都卡在"排队超时"，只能重启恢复。
        acquired = False
        try:
            while True:
                # 上一轮排队期间槽位可能已经到手（见 finally 里的说明）
                if pending.done() and not pending.cancelled() and pending.exception() is None:
                    acquired = True
                    break
                slice_timeout = tick
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.rejected += 1
                        raise ConcurrencyWaitTimeout(
                            f"{self.name} 排队超过 {_fmt_seconds(timeout)} 仍未获得执行槽位"
                            f"（上限 {self.limit}，在跑 {self.in_flight}）"
                        )
                    slice_timeout = min(tick, remaining)
                try:
                    await asyncio.wait_for(asyncio.shield(pending), timeout=slice_timeout)
                    acquired = True
                    break
                except asyncio.TimeoutError:
                    waited = time.monotonic() - start
                    self.max_wait = max(self.max_wait, waited)
                    logger.warning(
                        f"[Gate] {self.name} 排队 {_fmt_seconds(waited)}（上限 {self.limit}，"
                        f"在跑 {self.in_flight}，排队 {self.waiting}）"
                    )
                    if on_wait is not None:
                        try:
                            await on_wait()
                        except Exception as exc:
                            logger.debug(f"[Gate] 排队保活回调失败: {exc}")
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            self.admitted += 1
        finally:
            self.waiting -= 1
            if not acquired:
                if not pending.done():
                    pending.cancel()
                with contextlib.suppress(BaseException):
                    await pending
                # 取消与唤醒竞争：取消失败说明它已经拿到槽位，必须还回去
                if pending.done() and not pending.cancelled() and pending.exception() is None:
                    sem.release()

    def release(self) -> None:
        if self.in_flight > 0:
            self.in_flight -= 1
        if self._sem is not None:
            try:
                self._sem.release()
            except Exception as exc:  # pragma: no cover - 释放过量说明逻辑有 bug
                logger.warning(f"[Gate] {self.name} 释放槽位失败: {exc}")

    @property
    def available(self) -> int:
        sem = self._sem
        if sem is None:
            return self.limit
        return max(0, self.limit - self.in_flight)

    def stats(self) -> dict:
        return {
            "limit": self.limit,
            "in_flight": self.in_flight,
            "waiting": self.waiting,
            "peak": self.peak,
            "admitted": self.admitted,
            "rejected": self.rejected,
            "max_wait_seconds": round(self.max_wait, 1),
        }


# ─── 跨进程闸门（可选） ──────────────────────────────────────────────

# 抢配额：先清掉过期租约，再看是否还有空位。整个过程在 Redis 内原子完成。
_ACQUIRE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local lease = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) >= limit then
    return 0
end
redis.call('ZADD', key, now + lease, ARGV[1])
redis.call('PEXPIRE', key, lease * 3)
return 1
"""

# 续租：配额还在就顺延到期时间；已被清理（进程假死过久）返回 0 让调用方告警
_RENEW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[2])
local lease = tonumber(ARGV[3])
if redis.call('ZSCORE', key, ARGV[1]) then
    redis.call('ZADD', key, now + lease, ARGV[1])
    redis.call('PEXPIRE', key, lease * 3)
    return 1
end
return 0
"""


class LeaseGate:
    """基于 Redis 有序集合的全局并发上限（租约语义）。

    分数存"租约到期时间戳"，持有者每 lease/3 续一次；进程被 kill 或假死时
    没人续租，条目在下一次抢配额时被 ZREMRANGEBYSCORE 清掉，配额自动回收。
    这比"INCR/DECR 计数器"安全：后者在崩溃时会永久泄漏配额。
    """

    def __init__(self, name: str, limit: int, lease_seconds: float = 90.0,
                 poll_interval: float = 0.5):
        self.name = name
        self.limit = max(1, int(limit))
        self.key = f"iacp:gate:{name}"
        self.lease_ms = int(lease_seconds * 1000)
        self.poll_interval = poll_interval
        self.acquired = 0
        self.degraded = 0
        self._warned_at = 0.0

    @contextlib.asynccontextmanager
    async def hold(self, label: str = ""):
        token = await self._acquire(label)
        if token is None:
            # 降级：只受进程内闸门约束
            yield False
            return
        renewer = asyncio.create_task(self._renew_loop(token, label))
        try:
            yield True
        finally:
            renewer.cancel()
            with contextlib.suppress(BaseException):
                await renewer
            await self._release(token)

    async def _acquire(self, label: str = "") -> Optional[str]:
        from app.core.redis_client import get_redis

        token = f"{(label or 'x')[:8]}:{uuid.uuid4().hex[:12]}"
        deadline = time.monotonic() + max(1, settings.concurrency_wait_timeout)
        while True:
            try:
                r = await get_redis()
                ok = await r.eval(
                    _ACQUIRE_LUA, 1, self.key, token,
                    self.limit, _now_ms(), self.lease_ms,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.degraded += 1
                now = time.monotonic()
                if now - self._warned_at > 60:
                    self._warned_at = now
                    logger.warning(f"[Gate] 全局并发闸门不可用，降级为进程内限流: {exc}")
                return None
            if ok:
                self.acquired += 1
                return token
            if time.monotonic() >= deadline:
                raise ConcurrencyWaitTimeout(
                    f"全局并发已满（{self.limit}），排队超过 "
                    f"{settings.concurrency_wait_timeout}s"
                )
            await asyncio.sleep(self.poll_interval)

    async def _release(self, token: str) -> None:
        from app.core.redis_client import get_redis

        try:
            r = await get_redis()
            await r.zrem(self.key, token)
        except Exception as exc:
            logger.debug(f"[Gate] 释放全局配额失败（将由租约过期回收）: {exc}")

    async def _renew_loop(self, token: str, label: str) -> None:
        from app.core.redis_client import get_redis

        interval = max(5.0, self.lease_ms / 3000.0)
        while True:
            await asyncio.sleep(interval)
            try:
                r = await get_redis()
                ok = await r.eval(_RENEW_LUA, 1, self.key, token, _now_ms(), self.lease_ms)
                if not ok:
                    logger.warning(
                        f"[Gate] 全局配额租约已丢失（{label[:8]}），并发计数可能被低估"
                    )
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"[Gate] 全局配额续租失败: {exc}")

    def stats(self) -> dict:
        return {
            "limit": self.limit,
            "acquired": self.acquired,
            "degraded": self.degraded,
        }


# ─── 单例 ────────────────────────────────────────────────────────────

_gates: dict[str, LocalGate] = {}
_lease: Optional[LeaseGate] = None


def _get_local(name: str, limit: int) -> LocalGate:
    gate = _gates.get(name)
    if gate is None:
        gate = LocalGate(name, limit)
        _gates[name] = gate
    return gate


def task_gate() -> LocalGate:
    return _get_local("task", settings.concurrency_max_tasks)


def subtask_gate() -> LocalGate:
    return _get_local("subtask", settings.concurrency_max_subtasks)


def evidence_gate() -> LocalGate:
    return _get_local("evidence", settings.concurrency_max_evidence)


def lease_gate() -> Optional[LeaseGate]:
    """全局（跨进程）子任务闸门；CONCURRENCY_GLOBAL_SUBTASKS<=0 时不启用。"""
    global _lease
    limit = settings.concurrency_global_subtasks
    if limit <= 0:
        return None
    if _lease is None or _lease.limit != limit:
        _lease = LeaseGate("subtask", limit)
    return _lease


def reset_gates() -> None:
    """丢弃现有闸门实例（测试用：让新的限流配置生效）。"""
    global _lease
    _gates.clear()
    _lease = None


# ─── 使用入口 ────────────────────────────────────────────────────────


@contextlib.asynccontextmanager
async def task_slot(on_wait: Optional[Callable[[], Awaitable[None]]] = None):
    """任务级槽位：限制单进程同时推进的任务数。"""
    gate = task_gate()
    await gate.acquire(timeout=settings.concurrency_wait_timeout, on_wait=on_wait)
    try:
        yield
    finally:
        gate.release()


@contextlib.asynccontextmanager
async def subtask_slot(task_id: str = "",
                       on_wait: Optional[Callable[[], Awaitable[None]]] = None):
    """子任务级槽位：限制并发子任务数（进程内 + 可选的全局上限）。"""
    gate = subtask_gate()
    await gate.acquire(timeout=settings.concurrency_wait_timeout, on_wait=on_wait)
    try:
        cross = lease_gate()
        if cross is None:
            yield
        else:
            async with cross.hold(task_id):
                yield
    finally:
        gate.release()


@contextlib.asynccontextmanager
async def evidence_slot(timeout: float = 120.0):
    """证据索引槽位：限制同时进行的 embedding 编码数（CPU/内存都吃）。"""
    gate = evidence_gate()
    await gate.acquire(timeout=timeout)
    try:
        yield
    finally:
        gate.release()


def snapshot() -> dict:
    """当前并发占用情况，供 /health 观测"为什么任务在排队"。"""
    data = {
        "tasks": task_gate().stats(),
        "subtasks": subtask_gate().stats(),
        "evidence": evidence_gate().stats(),
    }
    cross = lease_gate()
    if cross is not None:
        data["global_subtasks"] = cross.stats()
    return data
