"""并发闸门的排队、租约与降级分支。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.core import concurrency
from app.core.concurrency import ConcurrencyWaitTimeout, LeaseGate, LocalGate


@pytest.mark.asyncio
async def test_local_gate_available_and_fmt():
    gate = LocalGate("cov-idle", 2)
    assert gate.available == 2
    await gate.acquire()
    assert gate.available == 1
    gate.release()
    assert concurrency._fmt_seconds(0.3) == "0.3s"
    assert concurrency._fmt_seconds(15) == "15s"


@pytest.mark.asyncio
async def test_local_gate_waits_then_acquires():
    gate = LocalGate("cov-wait", 1)
    await gate.acquire()
    ticks: list[int] = []

    async def _on_wait():
        ticks.append(1)
        gate.release()
        # 让 sem.acquire() 的唤醒回调先执行，下一轮循环走"已拿到槽位"分支
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    await gate.acquire(timeout=5, tick=0.01, on_wait=_on_wait)
    assert ticks
    gate.release()


@pytest.mark.asyncio
async def test_local_gate_keepalive_error_returns_slot():
    gate = LocalGate("cov-err", 1)
    await gate.acquire()

    async def _on_wait():
        gate.release()
        await asyncio.sleep(0)
        raise RuntimeError("keepalive failed")

    # 保活异常被吞掉，排队继续并在槽位释放后拿到入场券
    await asyncio.wait_for(
        gate.acquire(timeout=5, tick=0.01, on_wait=_on_wait), timeout=3
    )
    gate.release()
    assert gate.available == 1


@pytest.mark.asyncio
async def test_local_gate_timeout_rejects():
    gate = LocalGate("cov-full", 1)
    await gate.acquire()
    with pytest.raises(ConcurrencyWaitTimeout):
        await gate.acquire(timeout=0.05, tick=0.01)
    gate.release()
    assert gate.stats()["rejected"] == 1


@pytest.mark.asyncio
async def test_local_gate_external_cancel_returns_slot():
    gate = LocalGate("cov-cancel", 1)
    task = asyncio.create_task(gate.acquire(timeout=5, tick=0.001))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # 取消时槽位可能已分配给 pending，必须归还，不能泄漏
    await asyncio.wait_for(gate.acquire(timeout=1, tick=0.01), timeout=2)
    gate.release()


@pytest.mark.asyncio
async def test_lease_gate_degrades_without_redis(monkeypatch):
    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr("app.core.redis_client.get_redis", _boom)
    gate = LeaseGate("cov", 1, lease_seconds=30)
    async with gate.hold("label") as ok:
        assert ok is False
    assert gate.degraded == 1

    token = await gate._acquire("label")
    assert token is None
    await gate._release("token")  # 释放失败只记 debug，不抛


@pytest.mark.asyncio
async def test_lease_gate_acquire_release_and_renew(monkeypatch):
    real_sleep = asyncio.sleep

    class _Redis:
        def __init__(self, eval_result=1):
            self.eval_result = eval_result
            self.zrem_calls = 0

        async def eval(self, *args):
            if self.eval_result == "hang":
                await real_sleep(10)
            return self.eval_result

        async def zrem(self, *args):
            self.zrem_calls += 1

    redis = _Redis()

    async def _get_redis():
        return redis

    monkeypatch.setattr("app.core.redis_client.get_redis", _get_redis)
    gate = LeaseGate("cov", 2, lease_seconds=30)
    token = await gate._acquire("abcdefgh-label")
    assert token and gate.acquired == 1
    await gate._release(token)
    assert redis.zrem_calls == 1

    async def _fast_sleep(seconds):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    # 续租成功：持续循环，取消任务退出
    redis.eval_result = 1
    task = asyncio.create_task(gate._renew_loop(token, "abcdefgh"))
    await real_sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 租约已丢失：告警后主动退出
    redis.eval_result = 0
    await gate._renew_loop(token, "abcdefgh")

    # 续租时取消：CancelledError 必须继续上抛
    redis.eval_result = "hang"
    task = asyncio.create_task(gate._renew_loop(token, "abcdefgh"))
    await real_sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_lease_gate_acquire_timeout(monkeypatch):
    class _Redis:
        async def eval(self, *args):
            return 0

    async def _get_redis():
        return _Redis()

    monkeypatch.setattr("app.core.redis_client.get_redis", _get_redis)
    monkeypatch.setattr(concurrency.settings, "concurrency_wait_timeout", 1)
    gate = LeaseGate("cov", 1, poll_interval=0.05)
    with pytest.raises(ConcurrencyWaitTimeout):
        await gate._acquire("x")


def test_lease_gate_singleton_and_snapshot(monkeypatch):
    monkeypatch.setattr(concurrency.settings, "concurrency_global_subtasks", 2)
    concurrency.reset_gates()
    first = concurrency.lease_gate()
    assert first is not None and first.limit == 2
    monkeypatch.setattr(concurrency.settings, "concurrency_global_subtasks", 3)
    second = concurrency.lease_gate()
    assert second is not None and second.limit == 3 and second is not first

    @asynccontextmanager
    async def _hold(label=""):
        yield True

    fake = SimpleNamespace(
        hold=_hold,
        stats=lambda: {"limit": 3, "acquired": 0, "degraded": 0},
    )
    monkeypatch.setattr(concurrency, "lease_gate", lambda: fake)
    snap = concurrency.snapshot()
    assert "global_subtasks" in snap
    concurrency.reset_gates()


@pytest.mark.asyncio
async def test_subtask_slot_uses_cross_gate(monkeypatch):
    entered: list[str] = []

    @asynccontextmanager
    async def _hold(label=""):
        entered.append(label)
        yield True

    fake = SimpleNamespace(hold=_hold, stats=lambda: {})
    monkeypatch.setattr(concurrency, "lease_gate", lambda: fake)
    concurrency.reset_gates()
    async with concurrency.subtask_slot("task-1"):
        pass
    assert entered == ["task-1"]
    concurrency.reset_gates()
