"""补充行覆盖率测试：execution_engine / self_healing / redis_client / group_negotiation。

约束：不修改 app/ 业务代码；外部依赖（Redis 之外的网络、LLM、Docker）全部打桩。
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.core.redis_client as rc
from app.core.time_utils import utcnow
from app.models.agent import Agent
from app.models.base import Base
from app.models.group import AgentGroup
from app.models.intent import Intent
from app.models.message import Message
from app.models.project import Project
from app.models.race_conflict import RaceConflict
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ═══════════════════════════════════════════════════════════════════
# 通用夹具
# ═══════════════════════════════════════════════════════════════════

@pytest_asyncio.fixture
async def sqlite_db(tmp_path):
    """文件型 SQLite：多会话可见，便于 app.db.async_session 打桩。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'cov.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    yield engine, Session
    await engine.dispose()


@pytest_asyncio.fixture
async def db(sqlite_db):
    engine, Session = sqlite_db
    async with Session() as session:
        yield session


@pytest_asyncio.fixture
async def redis_ready():
    await rc.close_redis()
    client = await rc.get_redis()
    try:
        await client.ping()
    except Exception as exc:
        pytest.fail(
            f"需要 Redis：连接池/锁/订阅语义依赖真实 Redis，静默跳过会掩盖回归（{exc}）；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )
    yield client
    await rc.close_redis()


def _async_ctx(value):
    @asynccontextmanager
    async def _cm(*args, **kwargs):
        yield value

    return _cm()


# ═══════════════════════════════════════════════════════════════════
# redis_client.py
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_pubsub_pool_and_client(redis_ready):
    pool = await rc._get_pubsub_pool()
    assert pool is not None
    assert await rc._get_pubsub_pool() is pool
    client = await rc.get_pubsub_redis()
    assert client is not None
    await rc._close_quietly(client)


@pytest.mark.asyncio
async def test_close_quietly_variants():
    await rc._close_quietly(None)

    class WithDisconnect:
        called = False

        async def disconnect(self):
            WithDisconnect.called = True

    await rc._close_quietly(WithDisconnect())
    assert WithDisconnect.called

    class ClosedLoop:
        async def disconnect(self):
            raise RuntimeError("Event loop is closed")

    await rc._close_quietly(ClosedLoop())  # 预期吞掉

    class Boom:
        async def close(self):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await rc._close_quietly(Boom())


@pytest.mark.asyncio
async def test_close_redis_repeatable(redis_ready):
    await rc.close_redis()
    await rc.close_redis()


@pytest.mark.asyncio
async def test_acquire_release_lock_real(redis_ready):
    name = f"cov-lock-{uuid.uuid4().hex}"
    token = await rc.acquire_lock(name, ttl_seconds=10, retry_times=0)
    assert token and token != "fallback-no-redis"
    # 锁已被占用 → 重试耗尽返回 None
    assert await rc.acquire_lock(name, ttl_seconds=10, retry_times=1, retry_delay=0) is None
    assert await rc.release_lock(name, token) is True
    # 令牌不匹配 → False
    assert await rc.release_lock(name, "wrong-token") is False


@pytest.mark.asyncio
async def test_acquire_lock_retry_exhausted(monkeypatch):
    class FakeRedis:
        async def set(self, *args, **kwargs):
            return False

    async def fake_get_redis():
        return FakeRedis()

    monkeypatch.setattr(rc, "get_redis", fake_get_redis)
    assert await rc.acquire_lock("x", retry_times=1, retry_delay=0) is None


@pytest.mark.asyncio
async def test_acquire_lock_redis_down_single_worker(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    rc._fallback_locks.clear()
    token = await rc.acquire_lock("cov-fallback-lock", ttl_seconds=10)
    assert token == "fallback-no-redis"
    # 进程内兜底未过期 → 第二次拿不到
    assert await rc.acquire_lock("cov-fallback-lock", ttl_seconds=10) is None
    assert await rc.release_lock("cov-fallback-lock", token) is True
    assert "cov-fallback-lock" not in rc._fallback_locks


@pytest.mark.asyncio
async def test_acquire_lock_redis_down_multi_worker(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 2)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    assert await rc.acquire_lock("cov-multi-lock") is None


@pytest.mark.asyncio
async def test_release_lock_error_and_force_release(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    assert await rc.release_lock("l", "tok") is False
    assert await rc.force_release_lock("l") is False


@pytest.mark.asyncio
async def test_force_release_lock_real(redis_ready):
    name = f"cov-force-{uuid.uuid4().hex}"
    await rc.acquire_lock(name, retry_times=0)
    assert await rc.force_release_lock(name) is True


@pytest.mark.asyncio
async def test_rate_limit_fixed_window_real(redis_ready):
    key = f"cov-rl-{uuid.uuid4().hex}"
    await rc.rate_limit_incr(key, 60)
    assert await rc.rate_limit_count(key, 60) == 1
    await rc.rate_limit_reset(key)
    assert await rc.rate_limit_count(key, 60) == 0


@pytest.mark.asyncio
async def test_rate_limit_sliding_real(redis_ready):
    key = f"cov-sw-{uuid.uuid4().hex}"
    await rc.rate_limit_sliding_hit(key, 60)
    assert await rc.rate_limit_sliding_count(key, 60) == 1


@pytest.mark.asyncio
async def test_rate_limits_fallback_single_worker(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    rc._fallback_rate_limits.clear()
    rc._fallback_sliding.clear()
    key = f"cov-fb-{uuid.uuid4().hex}"
    assert await rc.rate_limit_count(key, 60) == 0
    await rc.rate_limit_incr(key, 60)
    assert await rc.rate_limit_count(key, 60) == 1
    await rc.rate_limit_reset(key)
    assert key not in rc._fallback_rate_limits

    assert await rc.rate_limit_sliding_count(key, 60) == 0
    await rc.rate_limit_sliding_hit(key, 60)
    assert await rc.rate_limit_sliding_count(key, 60) == 1


@pytest.mark.asyncio
async def test_rate_limits_multi_worker_raises(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 2)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    from app.config import settings

    monkeypatch.setattr(settings, "limits_fail_open_on_redis_error", False)
    with pytest.raises(rc.RateLimitBackendUnavailable):
        await rc.rate_limit_count("k", 60)
    with pytest.raises(rc.RateLimitBackendUnavailable):
        await rc.rate_limit_incr("k", 60)
    with pytest.raises(rc.RateLimitBackendUnavailable):
        await rc.rate_limit_sliding_count("k", 60)
    with pytest.raises(rc.RateLimitBackendUnavailable):
        await rc.rate_limit_sliding_hit("k", 60)


@pytest.mark.asyncio
async def test_rate_limits_multi_worker_fail_open(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 2)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    from app.config import settings

    monkeypatch.setattr(settings, "limits_fail_open_on_redis_error", True)
    rc._fallback_rate_limits.clear()
    rc._fallback_sliding.clear()
    key = f"cov-fo-{uuid.uuid4().hex}"
    assert await rc.rate_limit_count(key, 60) == 0
    await rc.rate_limit_incr(key, 60)
    assert await rc.rate_limit_sliding_count(key, 60) == 0
    await rc.rate_limit_sliding_hit(key, 60)


@pytest.mark.asyncio
async def test_publish_events_real_and_failure(monkeypatch, redis_ready):
    assert await rc.publish_event("cov:chan", {"a": 1}) >= 0
    n = await rc.publish_task_status("t1", "running")
    assert n >= 0
    n = await rc.publish_task_status("t1", "running", extra={"state_version": 7})
    assert n >= 0
    n = await rc.publish_subtask_status("t1", "s1", "running")
    assert n >= 0
    n = await rc.publish_subtask_status("t1", "s1", "running", extra={"state_version": 3})
    assert n >= 0
    n = await rc.publish_subtask_stream("t1", "s1", "delta")
    assert n >= 0
    assert await rc._next_state_version("t1") >= 1

    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    assert await rc.publish_event("cov:chan", {"a": 1}) == -1
    assert await rc._next_state_version("t1") == 0


@pytest.mark.asyncio
async def test_subscribe_channel_fake_pubsub(monkeypatch):
    class FakePubSub:
        async def subscribe(self, channel):
            self.channel = channel

        async def listen(self):
            yield {"type": "subscribe", "data": 1}
            yield {"type": "message", "data": json.dumps({"hello": "world"})}

        async def unsubscribe(self, channel):
            self.unsubscribed = channel

        async def close(self):
            self.closed = True

    class FakeRedis:
        def pubsub(self):
            return FakePubSub()

    async def fake_get_pubsub_redis():
        return FakeRedis()

    monkeypatch.setattr(rc, "get_pubsub_redis", fake_get_pubsub_redis)
    items = [item async for item in rc.subscribe_channel("cov:chan")]
    assert items == [{"hello": "world"}]


@pytest.mark.asyncio
async def test_health_check_and_cancel_signals(redis_ready, monkeypatch):
    ok, msg = await rc.redis_health_check()
    assert ok is True and msg == "connected"

    task_id = f"cov-cancel-{uuid.uuid4().hex}"
    rc._local_cancellations.clear()
    assert await rc.signal_cancel(task_id, ttl_seconds=30) is True
    assert await rc.check_cancellation(task_id) is True
    await rc.clear_cancellation(task_id)
    assert await rc.check_cancellation(task_id) is False

    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    ok, msg = await rc.redis_health_check()
    assert ok is False and "disconnected" in msg

    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    rc._local_cancellations.clear()
    assert await rc.signal_cancel(task_id, ttl_seconds=30) is False
    assert await rc.check_cancellation(task_id) is True
    await rc.clear_cancellation(task_id)
    assert task_id not in rc._local_cancellations

    monkeypatch.setattr(rc, "get_worker_count", lambda: 2)
    assert await rc.signal_cancel(task_id) is False
    assert await rc.check_cancellation(task_id) is True


@pytest.mark.asyncio
async def test_worker_registry(redis_ready, monkeypatch):
    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    count = await rc.refresh_worker_registry(ttl=5)
    assert count >= 1
    await rc.unregister_worker()

    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    assert await rc.refresh_worker_registry() >= 1
    await rc.unregister_worker()  # 异常被吞
    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    assert rc.get_effective_worker_count() >= 1


@pytest.mark.asyncio
async def test_redis_fallback_edge_branches(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    monkeypatch.setattr(rc, "get_worker_count", lambda: 1)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)
    bucket, _ = rc._rate_bucket(60)

    key = f"cov-roll-{uuid.uuid4().hex}"
    rc._fallback_rate_limits.clear()
    rc._fallback_rate_limits[key] = (5, bucket - 1)
    await rc.rate_limit_incr(key, 60)
    assert rc._fallback_rate_limits[key][0] == 1

    rc._fallback_rate_limits.clear()
    for i in range(10001):
        rc._fallback_rate_limits[f"k{i}"] = (1, bucket)
    await rc.rate_limit_incr("newkey", 60)
    assert len(rc._fallback_rate_limits) <= 1

    rc._fallback_sliding.clear()
    rc._fallback_sliding["sk"] = deque([0, time.time()])
    assert await rc.rate_limit_sliding_count("sk", 60) == 1

    rc._fallback_sliding.clear()
    for i in range(10001):
        rc._fallback_sliding[f"s{i}"] = deque()
    await rc.rate_limit_sliding_hit("newsw", 60)
    assert len(rc._fallback_sliding) <= 1

    rc._local_cancellations.clear()
    assert await rc.check_cancellation("cov-none") is False


@pytest.mark.asyncio
async def test_close_redis_with_pubsub(monkeypatch):
    class Closable:
        async def disconnect(self):
            return None

    monkeypatch.setattr(rc, "_pubsub", Closable())
    monkeypatch.setattr(rc, "_pool", Closable())
    monkeypatch.setattr(rc, "_pubsub_pool", Closable())
    await rc.close_redis()
    assert rc._pubsub is None and rc._pool is None and rc._pubsub_pool is None


@pytest.mark.asyncio
async def test_task_heartbeat_and_flash_queue(redis_ready, monkeypatch):
    task_id = f"cov-hb-{uuid.uuid4().hex}"
    assert await rc.touch_task_heartbeat(task_id) is True
    assert await rc.task_heartbeat_alive(task_id) is True
    await rc.clear_task_heartbeat(task_id)
    assert await rc.task_heartbeat_alive(task_id) is False

    from app.config import settings

    monkeypatch.setattr(settings, "flash_queue_key", f"cov:queue:{uuid.uuid4().hex}")
    assert await rc.push_flash_task(task_id) is True
    assert await rc.flash_queue_depth() == 1
    assert await rc.pop_flash_task(timeout=1) == task_id
    assert await rc.pop_flash_task(timeout=1) is None

    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", boom)
    assert await rc.touch_task_heartbeat(task_id) is False
    assert await rc.task_heartbeat_alive(task_id) is None
    await rc.clear_task_heartbeat(task_id)
    assert await rc.push_flash_task(task_id) is False
    assert await rc.pop_flash_task(timeout=0.01) is None
    assert await rc.flash_queue_depth() == 0


# ═══════════════════════════════════════════════════════════════════
# self_healing.py
# ═══════════════════════════════════════════════════════════════════

import app.core.self_healing as sh


class FakeCB:
    def __init__(self, allowed=None):
        self.allowed = allowed or {}
        self.successes = []
        self.failures = []

    async def acquire_request(self, key):
        value = self.allowed.get(key, True)
        if isinstance(value, tuple):
            return value
        return value, "tok"

    async def record_success(self, key, token=""):
        self.successes.append(key)

    async def record_failure(self, key, token=""):
        self.failures.append(key)


def _seq_cancel(values):
    state = {"i": 0}

    async def _check(task_id):
        index = state["i"]
        state["i"] += 1
        return values[min(index, len(values) - 1)]

    return _check


def _agent_dict(agent_id, agent_type="code_agent", name=None):
    return {"id": agent_id, "name": name or agent_id, "type": agent_type, "capabilities": []}


async def _async_noop(ctx, exc):
    return None


@pytest.mark.asyncio
async def test_check_task_cancelled_edges(monkeypatch):
    assert await sh._check_task_cancelled("") is False

    async def boom(task_id):
        raise RuntimeError("redis down")

    monkeypatch.setattr("app.core.redis_client.check_cancellation", boom)
    assert await sh._check_task_cancelled("t1") is False


def test_get_max_retries_and_config(monkeypatch):
    class BadSettings:
        def __getattr__(self, name):
            raise RuntimeError("no settings")

    monkeypatch.setattr("app.config.settings", BadSettings())
    assert sh._get_max_retries() == 3
    assert sh.get_healing_config() is sh.HEALING_CONFIG


@pytest.mark.asyncio
async def test_circuit_reset_failure(monkeypatch):
    class BadRedis:
        async def delete(self, key):
            raise RuntimeError("redis down")

    async def fake_get_redis(self):
        return BadRedis()

    monkeypatch.setattr(sh.CircuitBreaker, "_get_redis", fake_get_redis)
    await sh.CircuitBreaker().reset("x")


@pytest.mark.asyncio
async def test_with_retry_success_and_retry(monkeypatch):
    calls = []

    async def ok():
        calls.append(1)
        return "ok"

    assert await sh.with_retry(ok, max_retries=0) == "ok"

    attempts = {"n": 0}
    retries = []

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise ValueError("fail once")
        return "done"

    async def on_retry(attempt, exc):
        retries.append((attempt, type(exc).__name__))

    assert await sh.with_retry(flaky, max_retries=2, on_retry=on_retry) == "done"
    assert retries == [(1, "ValueError")]


@pytest.mark.asyncio
async def test_with_retry_exhausted(monkeypatch):
    async def always_fail():
        raise ValueError("always")

    original_sleep = asyncio.sleep

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(sh.asyncio, "sleep", fast_sleep)
    try:
        with pytest.raises(ValueError):
            await sh.with_retry(always_fail, max_retries=1)
    finally:
        monkeypatch.setattr(sh.asyncio, "sleep", original_sleep)


@pytest.mark.asyncio
async def test_self_healing_cancelled_before_primary(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([True]))
    with pytest.raises(sh.TaskCancelledError):
        await sh.self_healing_execute(
            primary_agent_id="p", agent_type="code_agent", db=None,
            execute_with_agent=None, execute_llm_fallback=None, task_id="t1",
        )


@pytest.mark.asyncio
async def test_self_healing_primary_success_on_attempt(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    seen = []

    async def execute(agent_id, agent_type, attempt):
        return {"ok": agent_id}

    async def on_attempt(ctx, exc):
        seen.append((ctx.agent_id, exc))

    result = await sh.self_healing_execute(
        primary_agent_id="p", agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=None,
        on_attempt=on_attempt,
    )
    assert result == {"ok": "p"}
    assert seen == [("p", None)]
    assert cb.successes == ["p"]


@pytest.mark.asyncio
async def test_self_healing_failover_semantic_sort_and_success(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return [_agent_dict("a1"), _agent_dict("a2")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    def search_agents(query, top_k, valid_ids):
        return [("a2", 0.9), ("a1", 0.1)]

    monkeypatch.setattr("app.core.agent_discovery.search_agents", search_agents)
    called = []

    async def execute(agent_id, agent_type, attempt):
        called.append(agent_id)
        return {"ok": agent_id}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=None,
        query_text="做一个登录服务",
        on_attempt=_async_noop,
    )
    assert result == {"ok": "a2"}
    assert called == ["a2"]


@pytest.mark.asyncio
async def test_self_healing_failover_cancelled(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([True]))

    async def fake_list(db, owner_id=""):
        return [_agent_dict("a1")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    with pytest.raises(sh.TaskCancelledError):
        await sh.self_healing_execute(
            primary_agent_id=None, agent_type="code_agent", db=None,
            execute_with_agent=None, execute_llm_fallback=None, task_id="t1",
        )


@pytest.mark.asyncio
async def test_self_healing_failover_blocked_then_llm(monkeypatch):
    cb = FakeCB({"a1": (False, "")})
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return [_agent_dict("a1")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    calls = []

    async def llm(agent_type, attempt):
        calls.append((agent_type, attempt))
        return {"ok": "llm"}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=None, execute_llm_fallback=llm,
    )
    assert result == {"ok": "llm"} and calls


@pytest.mark.asyncio
async def test_self_healing_failover_failure_then_llm(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return [_agent_dict("a1")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    async def execute(agent_id, agent_type, attempt):
        raise RuntimeError("alt down")

    async def llm(agent_type, attempt):
        return {"ok": "llm"}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=llm,
        on_attempt=_async_noop,
    )
    assert result == {"ok": "llm"}
    assert cb.failures == ["a1"]


@pytest.mark.asyncio
async def test_self_healing_degradation_cancelled(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([True]))

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    with pytest.raises(sh.TaskCancelledError):
        await sh.self_healing_execute(
            primary_agent_id=None, agent_type="code_agent", db=None,
            execute_with_agent=None, execute_llm_fallback=None, task_id="t1",
        )


@pytest.mark.asyncio
async def test_self_healing_skips_original_type_and_llm(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: ["code_agent", None])

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    seen = []

    async def llm(agent_type, attempt):
        seen.append((agent_type, attempt))
        return {"ok": "llm"}

    async def on_attempt(ctx, exc):
        seen.append(("attempt", ctx.is_degraded))

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=None, execute_llm_fallback=llm, on_attempt=on_attempt,
    )
    assert result == {"ok": "llm"}
    assert seen[0] == ("code_agent", 0)


@pytest.mark.asyncio
async def test_self_healing_llm_fallback_failure(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: [None])

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    async def llm(agent_type, attempt):
        raise RuntimeError("llm down")

    attempts = []

    async def on_attempt(ctx, exc):
        attempts.append(exc)

    with pytest.raises(RuntimeError) as excinfo:
        await sh.self_healing_execute(
            primary_agent_id=None, agent_type="code_agent", db=None,
            execute_with_agent=None, execute_llm_fallback=llm,
            on_attempt=on_attempt,
        )
    assert "llm down" in str(excinfo.value)
    assert attempts and isinstance(attempts[-1], RuntimeError)


@pytest.mark.asyncio
async def test_self_healing_degrades_to_other_agent(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: ["doc_agent", None])

    async def fake_list(db, owner_id=""):
        return [_agent_dict("d1", "doc_agent")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    called = []

    async def execute(agent_id, agent_type, attempt):
        called.append((agent_id, agent_type))
        return {"ok": agent_id}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=None,
        on_attempt=_async_noop,
    )
    assert result == {"ok": "d1"}
    assert called == [("d1", "doc_agent")]


@pytest.mark.asyncio
async def test_self_healing_degrades_agent_failure_then_llm(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: ["doc_agent"])

    async def fake_list(db, owner_id=""):
        return [_agent_dict("d1", "doc_agent")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    async def execute(agent_id, agent_type, attempt):
        raise RuntimeError("doc down")

    async def llm(agent_type, attempt):
        raise RuntimeError("llm also down")

    with pytest.raises(RuntimeError) as excinfo:
        await sh.self_healing_execute(
            primary_agent_id=None, agent_type="code_agent", db=None,
            execute_with_agent=execute, execute_llm_fallback=llm,
            on_attempt=_async_noop,
        )
    assert "llm also down" in str(excinfo.value)
    assert cb.failures == ["d1"]


@pytest.mark.asyncio
async def test_self_healing_llm_for_degraded_type(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: ["doc_agent", None])

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    seen = []

    async def llm(agent_type, attempt):
        seen.append(agent_type)
        return {"ok": agent_type}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=None, execute_llm_fallback=llm,
        on_attempt=_async_noop,
    )
    assert result == {"ok": "doc_agent"}
    assert seen == ["doc_agent"]


@pytest.mark.asyncio
async def test_self_healing_final_error_without_last_error(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setitem(sh.HEALING_CONFIG, "degradation_enabled", False)

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    with pytest.raises(RuntimeError) as excinfo:
        await sh.self_healing_execute(
            primary_agent_id=None, agent_type="code_agent", db=None,
            execute_with_agent=None, execute_llm_fallback=None,
        )
    assert "无可用 Agent" in str(excinfo.value)


def test_adaptive_params_variants():
    assert sh.AdaptiveParams.for_attempt(0, 0.3)["temperature"] == 0.3
    assert sh.AdaptiveParams.for_attempt(10)["temperature"] == 0.9
    base = "任务"
    assert sh.AdaptiveParams.simplify_prompt(base, 0) == base
    assert "核心" in sh.AdaptiveParams.simplify_prompt(base, 1)
    assert "省略解释" in sh.AdaptiveParams.simplify_prompt(base, 5)
    assert isinstance(sh._get_max_retries(), int)
    assert sh.get_circuit_breaker() is sh.get_circuit_breaker()


@pytest.mark.asyncio
async def test_with_retry_uses_settings_default():
    async def ok():
        return "ok"

    assert await sh.with_retry(ok) == "ok"


@pytest.mark.asyncio
async def test_circuit_breaker_redis_unavailable_paths(monkeypatch):
    async def boom(self):
        raise RuntimeError("redis down")

    monkeypatch.setattr(sh.CircuitBreaker, "_get_redis", boom)
    cb = sh.CircuitBreaker()
    assert (await cb._read("x"))["state"] == sh.CircuitState.CLOSED
    assert await cb.acquire_request("x") == (True, "")
    await cb.record_success("x")
    await cb.record_failure("x")


@pytest.mark.asyncio
async def test_circuit_breaker_real_state_machine(redis_ready):
    cb = sh.CircuitBreaker()
    key = f"cov-cb-{uuid.uuid4().hex}"
    await cb.reset(key)
    assert (await cb.get_state(key)).value == "closed"
    assert await cb.allow_request(key)

    for _ in range(sh.HEALING_CONFIG["circuit_failure_threshold"]):
        await cb.record_failure(key)
    assert (await cb.get_state(key)).value == "open"
    assert await cb.acquire_request(key) == (False, "")

    r = await rc.get_redis()
    await r.hset(cb._key(key), "opened_at", 0)
    allowed, token = await cb.acquire_request(key)
    assert allowed and token
    assert (await cb.acquire_request(key))[0] is False  # 探测进行中

    # 过期令牌不能改变状态
    await cb.record_success(key, "stale")
    assert (await cb.get_state(key)).value == "half_open"
    await cb.record_failure(key, token)
    assert (await cb.get_state(key)).value == "open"

    # HALF_OPEN 连续成功 → CLOSED
    await r.hset(cb._key(key), "opened_at", 0)
    allowed, probe = await cb.acquire_request(key)
    for index in range(sh.HEALING_CONFIG["circuit_success_to_close"]):
        if index > 0:
            allowed, probe = await cb.acquire_request(key)
        await cb.record_success(key, probe)
    assert (await cb.get_state(key)).value == "closed"


@pytest.mark.asyncio
async def test_self_healing_circuit_open_then_group_help_errors(monkeypatch):
    cb = FakeCB({"p": (False, "")})
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    seen = {}

    async def broken_backup(ctx, failed_ids):
        seen["error"] = ctx.last_error
        seen["failed"] = list(failed_ids)
        raise RuntimeError("group bus down")

    async def llm(agent_type, attempt):
        return {"ok": "llm"}

    result = await sh.self_healing_execute(
        primary_agent_id="p", agent_type="code_agent", db=None,
        execute_with_agent=None, execute_llm_fallback=llm,
        find_backup=broken_backup,
    )
    assert result == {"ok": "llm"}
    assert isinstance(seen["error"], sh.CircuitOpenError)
    assert seen["failed"] == ["p"]


@pytest.mark.asyncio
async def test_self_healing_group_helper_success_and_failure(monkeypatch):
    cb = FakeCB()
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)
    calls = []

    async def execute(agent_id, agent_type, attempt):
        calls.append(agent_id)
        if agent_id == "p":
            raise RuntimeError("primary down")
        return {"ok": agent_id}

    async def find_backup(ctx, failed_ids):
        return {"id": "helper", "name": "Helper"}

    async def on_attempt(ctx, exc):
        calls.append(("attempt", exc is not None))

    result = await sh.self_healing_execute(
        primary_agent_id="p", agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=None,
        find_backup=find_backup, on_attempt=on_attempt,
    )
    assert result == {"ok": "helper"}
    assert ("attempt", False) in calls

    # 接手者也失败 → on_attempt 记录失败并继续原链路
    async def execute_fail(agent_id, agent_type, attempt):
        calls.append(agent_id)
        raise RuntimeError("all down")

    async def llm(agent_type, attempt):
        return {"ok": "llm"}

    result = await sh.self_healing_execute(
        primary_agent_id="p", agent_type="code_agent", db=None,
        execute_with_agent=execute_fail, execute_llm_fallback=llm,
        find_backup=find_backup, on_attempt=on_attempt,
    )
    assert result == {"ok": "llm"}
    assert ("attempt", True) in calls


@pytest.mark.asyncio
async def test_self_healing_group_help_cancelled(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False, True]))

    async def execute(agent_id, agent_type, attempt):
        raise RuntimeError("primary down")

    async def find_backup(ctx, failed_ids):
        return {"id": "helper"}

    with pytest.raises(sh.TaskCancelledError):
        await sh.self_healing_execute(
            primary_agent_id="p", agent_type="code_agent", db=None,
            execute_with_agent=execute, execute_llm_fallback=None,
            find_backup=find_backup, task_id="t1",
        )


@pytest.mark.asyncio
async def test_self_healing_semantic_sort_error_falls_back(monkeypatch):
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: FakeCB())
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))

    async def fake_list(db, owner_id=""):
        return [_agent_dict("a1"), _agent_dict("a2")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    def boom(*args, **kwargs):
        raise RuntimeError("embedding down")

    monkeypatch.setattr("app.core.agent_discovery.search_agents", boom)

    async def execute(agent_id, agent_type, attempt):
        return {"ok": agent_id}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=None,
        query_text="做一个登录服务",
    )
    assert result["ok"] in ("a1", "a2")


@pytest.mark.asyncio
async def test_self_healing_degraded_agent_blocked_by_circuit(monkeypatch):
    cb = FakeCB({"d1": (False, "")})
    monkeypatch.setattr(sh, "get_circuit_breaker", lambda: cb)
    monkeypatch.setattr(sh, "_check_task_cancelled", _seq_cancel([False]))
    monkeypatch.setattr(sh, "get_degradation_agent_types", lambda _t: ["doc_agent", None])

    async def fake_list(db, owner_id=""):
        return [_agent_dict("d1", "doc_agent")]

    monkeypatch.setattr("app.services.agent_service.list_online_agents", fake_list)

    async def llm(agent_type, attempt):
        return {"ok": agent_type}

    result = await sh.self_healing_execute(
        primary_agent_id=None, agent_type="code_agent", db=None,
        execute_with_agent=None, execute_llm_fallback=llm,
    )
    assert result == {"ok": "doc_agent"}


# ═══════════════════════════════════════════════════════════════════
# group_negotiation/（protocol/assignment/session/negotiate）
# ═══════════════════════════════════════════════════════════════════

import app.core.group_negotiation as gn


@pytest_asyncio.fixture
async def gn_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _no_cancel(task_id):
        return False

    async def _heartbeat(task_id, ttl_seconds=0):
        return True

    async def _rates(agent_ids, smoothed=True):
        return {}

    monkeypatch.setattr("app.core.redis_client.check_cancellation", _no_cancel)
    monkeypatch.setattr("app.core.redis_client.touch_task_heartbeat", _heartbeat)
    monkeypatch.setattr("app.core.agent_metrics.success_rates", _rates)

    async def _cfg_none(*args, **kwargs):
        return None

    monkeypatch.setattr("app.core.llm_client.resolve_agent_config_by_id", _cfg_none)
    monkeypatch.setattr("app.core.llm_client.resolve_registered_agent_config", _cfg_none)
    async with factory() as session:
        yield session
    await engine.dispose()


def _mk_agent(agent_id, agent_type="code_agent", status="online"):
    return Agent(
        id=agent_id, name=f"Agent-{agent_id}", type=agent_type,
        endpoint="http://agent", status=status, capabilities=[],
    )


async def _seed_gn(db, node_types=("code_agent",)):
    task = Task(id=f"t-{uuid.uuid4().hex[:8]}", status="pending", owner_id="u1", runtime_profile="flash")
    db.add(task)
    subtasks = []
    for index, agent_type in enumerate(node_types):
        st = SubTask(
            task_id=task.id, node_id=f"n{index + 1}", description=f"节点{index + 1}",
            status="pending",
            input_data={"agent_type": agent_type, "task": "做一个登录服务", "files": []},
        )
        db.add(st)
        subtasks.append(st)
    for agent in (
        _mk_agent("code-1"), _mk_agent("code-2"), _mk_agent("doc-1", "doc_agent")
    ):
        db.add(agent)
    await db.commit()
    return task, subtasks


def _speak_stub(script=None, raise_for=None):
    calls = []

    async def speak(agent, payload):
        calls.append((agent.id, payload["phase"]))
        if raise_for and agent.id in raise_for:
            raise raise_for[agent.id]
        phase = payload["phase"]
        return (script or {}).get(agent.id, {}).get(phase, {"action": "silent"})

    speak.calls = calls
    return speak


def test_group_confidence_edges():
    assert gn._confidence_of("abc") == 0.5
    assert gn._confidence_of("80") == pytest.approx(0.8)
    assert gn._confidence_of(None) == 0.5
    assert gn._confidence_of("150%") == pytest.approx(0.015)


def test_parse_speak_edge_shapes():
    utt = gn.parse_speak(
        {"claims": ["n1", 123, {"node": "n2"}], "yields": "n1"},
        "a", {"n1", "n2"}, 2,
    )
    assert {c.node_id for c in utt.claims} == {"n1", "n2"}
    assert utt.yields == ["n1"]
    assert gn.parse_speak([], "a", {"n1"}).error


def test_draft_empty_and_level_summary():
    assert gn.draft_assignment({"n1": []}, {}) == {}
    result = gn.LevelResult(level=0, status="formed", consensus="full", assignments={})
    summary = result.summary()
    assert summary["level"] == 0 and summary["assignments"] == {}


@pytest.mark.asyncio
async def test_load_meta_metrics_failure(gn_db, monkeypatch):
    async def boom(ids, smoothed=True):
        raise RuntimeError("metrics down")

    monkeypatch.setattr("app.core.agent_metrics.success_rates", boom)
    meta = await gn._load_meta(gn_db, [SimpleNamespace(id="a1")])
    assert meta["a1"]["success_rate"] is None


def test_agent_task_token_decrypt_failure(monkeypatch):
    def boom(value):
        raise ValueError("bad token")

    monkeypatch.setattr("app.schemas.agent.decrypt_api_key", boom)
    from app.config import settings

    monkeypatch.setattr(settings, "agent_task_token", "shared")
    token = gn._agent_task_token(SimpleNamespace(id="a1", auth_token_enc="enc"))
    assert token == "shared"


@pytest.mark.asyncio
async def test_speak_to_agent_response_shapes(monkeypatch):
    class FakeResp:
        def __init__(self, status=200, data=None, content=None):
            self.status_code = status
            self._data = data
            self.content = content if content is not None else json.dumps(data or {}).encode()

        def raise_for_status(self):
            if self.status_code >= 400 and self.status_code != 404:
                raise RuntimeError("http error")

        def json(self):
            return self._data

    class FakeClient:
        response = FakeResp(data={"action": "join"})

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return FakeClient.response

    monkeypatch.setattr(gn.httpx, "AsyncClient", FakeClient)
    agent = SimpleNamespace(id="a1", endpoint="http://a", auth_token_enc="")
    assert await gn.speak_to_agent(agent, {}) == {"action": "join"}

    FakeClient.response = FakeResp(status=404)
    with pytest.raises(gn.GroupSpeakUnsupported):
        await gn.speak_to_agent(agent, {})

    FakeClient.response = FakeResp(data={}, content=b"x" * (gn._MAX_SPEAK_RESPONSE_BYTES + 1))
    with pytest.raises(ValueError):
        await gn.speak_to_agent(agent, {})

    FakeClient.response = FakeResp(data=["not", "dict"])
    assert await gn.speak_to_agent(agent, {}) == {}


def test_speak_payload_includes_proxy():
    payload = gn._speak_payload(
        group_id="g", task_id="t", round_no=1, phase="assess", level=0,
        agent=SimpleNamespace(id="a1", name="A", type="code_agent"),
        profile={"load": 0, "success_rate": None}, task_text="t",
        cards=[], transcript=[], draft_view={},
        proxy={"token": "x", "model": "m"},
    )
    assert payload["model_proxy"]["token"] == "x"


@pytest.mark.asyncio
async def test_negotiate_without_agents_falls_back(gn_db):
    task = Task(id=f"t-{uuid.uuid4().hex[:8]}", status="pending", owner_id="u1")
    gn_db.add(task)
    st = SubTask(task_id=task.id, node_id="n1", description="节点1", status="pending",
                 input_data={"agent_type": "code_agent"})
    gn_db.add(st)
    await gn_db.commit()
    result = await gn.negotiate_level(gn_db, task, 0, [st], owner_id="u1", speak=_speak_stub())
    assert result.status == "fallback"


@pytest.mark.asyncio
async def test_negotiate_interrupted_by_cancel(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 1)

    async def cancelled(task_id):
        return True

    monkeypatch.setattr("app.core.redis_client.check_cancellation", cancelled)
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=_speak_stub())
    assert result.status == "interrupted"


@pytest.mark.asyncio
async def test_negotiate_speak_exceptions_fall_back(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    speak = _speak_stub(raise_for={
        "code-1": gn.GroupSpeakUnsupported("no endpoint"),
        "code-2": RuntimeError("timeout"),
        "doc-1": RuntimeError("timeout"),
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    assert result.status == "fallback"


@pytest.mark.asyncio
async def test_negotiate_leave_in_negotiate_round(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 2)
    speak = _speak_stub({
        "code-1": {
            "assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]},
            "negotiate": {"action": "leave", "text": "退出"},
        }
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    # 认领被 leave 清空 → 回退集中式授标
    assert result.status == "fallback"


@pytest.mark.asyncio
async def test_request_help_no_members(gn_db):
    task = Task(id=f"t-{uuid.uuid4().hex[:8]}", status="pending", owner_id="u1")
    gn_db.add(task)
    st = SubTask(task_id=task.id, node_id="n1", description="节点1", status="failed")
    gn_db.add(st)
    gn_db.add(AgentGroup(id=f"grp-{task.id}", task_id=task.id, status="negotiating"))
    await gn_db.commit()
    assert await gn.request_help(gn_db, st, owner_id="u1", speak=_speak_stub()) is None


@pytest.mark.asyncio
async def test_request_help_speak_exception(gn_db, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed_gn(gn_db)
    # 先协商建群并留下 topic 消息（求助取最近记录时应跳过 topic）
    await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=_speak_stub({}))
    st = subtasks[0]
    speak = _speak_stub(
        script={"code-2": {"help": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.8}]}}},
        raise_for={"code-1": RuntimeError("timeout"), "doc-1": RuntimeError("timeout")},
    )
    helper = await gn.request_help(
        gn_db, st, owner_id="u1", failed_agent_ids=["code-1"], reason="超时", speak=speak
    )
    assert helper is not None and helper.id == "code-2"


@pytest.mark.asyncio
async def test_close_task_group_success_and_failure(gn_db, sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    async with Session() as session:
        task = Task(id=f"t-{uuid.uuid4().hex[:8]}", status="completed", owner_id="u1")
        session.add(task)
        session.add(AgentGroup(id=f"grp-{task.id}", task_id=task.id, status="negotiating"))
        await session.commit()
        task_id = task.id

    monkeypatch.setattr("app.db.async_session", Session)
    await gn.close_task_group(task_id)
    async with Session() as session:
        group = (await session.execute(
            select(AgentGroup).where(AgentGroup.task_id == task_id)
        )).scalar_one()
        assert group.status == "closed"

    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("db down")

    monkeypatch.setattr("app.db.async_session", BrokenFactory())
    await gn.close_task_group(task_id)


def test_parse_speak_dict_claims_and_disallowed_node():
    utt = gn.parse_speak({"claims": {"n1": 0.7, "bad": 0.9}}, "a", {"n1"})
    assert [c.node_id for c in utt.claims] == ["n1"]


def test_apply_utterance_yield_and_leave_directly():
    claims = {"n1": [gn.Claim("n1", "a", 0.5, "")], "n2": [gn.Claim("n2", "b", 0.5, "")]}
    gn.apply_utterance(claims, gn.Utterance(agent_id="a", action="propose", yields=["n1"]))
    assert claims["n1"] == []
    gn.apply_utterance(claims, gn.Utterance(agent_id="b", action="leave"))
    assert claims["n2"] == []
    assert gn.Assignment("n1", "a", 0.5, False, []).to_dict()["agent_id"] == "a"


def test_consensus_partial_and_unconfirmed():
    assignments = {
        "n1": gn.Assignment("n1", "a", 0.5, False, []),
        "n2": gn.Assignment("n2", "b", 0.5, False, []),
    }
    assert gn.consensus_of(assignments, {"a"}) == "partial"
    assert gn.consensus_of(assignments, {"a", "b"}) == "full"
    assert gn.consensus_of({}, set()) == "full"
    assert gn.consensus_of(assignments, set()) == "unconfirmed"


def test_build_transcript_truncation_and_phases_zero():
    entries = [
        {"round": i, "sender_id": "a", "action": "chat", "text": "x" * 1800}
        for i in range(6)
    ]
    transcript = gn.build_transcript(entries, {"a": "A"})
    assert len(transcript) < len(entries)
    assert transcript[-1]["round"] == 5
    assert gn._phases_for(0) == ["assess"]


@pytest.mark.asyncio
async def test_proxy_tokens_success_and_exception(gn_db, monkeypatch):
    cfg = SimpleNamespace(model="m1", provider="openai")
    token_calls = []

    def fake_token(task_id, agent_id, ttl):
        token_calls.append((task_id, agent_id, ttl))
        return "tok"

    monkeypatch.setattr("app.core.llm_token.create_agent_llm_token", fake_token)

    async def cfg_ok(db, agent_id, owner_id=None):
        return cfg

    monkeypatch.setattr("app.core.llm_client.resolve_agent_config_by_id", cfg_ok)
    tokens = await gn._proxy_tokens(gn_db, "t1", [SimpleNamespace(id="a1")], "u1", 60)
    assert tokens["a1"] == {"token": "tok", "model": "m1", "provider": "openai"}

    async def boom(*args, **kwargs):
        raise RuntimeError("cfg down")

    monkeypatch.setattr("app.core.llm_client.resolve_agent_config_by_id", boom)
    assert await gn._proxy_tokens(gn_db, "t1", [SimpleNamespace(id="a1")], "u1", 60) == {}


@pytest.mark.asyncio
async def test_negotiate_confirm_accept_marks_negotiated(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 3)
    speak = _speak_stub({
        "code-1": {
            "assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]},
            "negotiate": {"action": "chat", "text": "我来"},
            "confirm": {"action": "confirm"},
        }
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    assert result.status == "formed"
    assert subtasks[0].input_data["team_charter"]["source"] == "negotiated"


@pytest.mark.asyncio
async def test_negotiate_confirm_reject_withdraws(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 3)
    speak = _speak_stub({
        "code-1": {
            "assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]},
            "negotiate": {"action": "chat", "text": "我来"},
            "confirm": {"action": "reject", "text": "做不到"},
        }
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    assert result.status == "fallback"


@pytest.mark.asyncio
async def test_negotiate_unclaimed_unknown_type_has_no_award(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db, node_types=("code_agent", "weird_type"))
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    speak = _speak_stub({
        "code-1": {"assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]}}
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    assert result.status == "fallback"
    assert result.assignments["n2"]["agent_id"] is None


@pytest.mark.asyncio
async def test_negotiate_declined_member_and_empty_audience(gn_db, monkeypatch):
    task, subtasks = await _seed_gn(gn_db)
    from app.config import settings
    monkeypatch.setattr(settings, "team_group_max_rounds", 2)
    speak = _speak_stub({
        "doc-1": {"assess": {"action": "decline", "text": "不做代码"}},
        "code-1": {"assess": {"action": "decline", "text": "没空"}},
        "code-2": {"assess": {"action": "decline", "text": "没空"}},
    })
    result = await gn.negotiate_level(gn_db, task, 0, subtasks, owner_id="u1", speak=speak)
    # 全员拒绝 → 协商轮 audience 为空，直接回退
    assert result.status == "fallback"


@pytest.mark.asyncio
async def test_request_help_without_group(gn_db):
    task = Task(id=f"t-{uuid.uuid4().hex[:8]}", status="pending", owner_id="u1")
    gn_db.add(task)
    st = SubTask(task_id=task.id, node_id="n1", description="节点1", status="failed")
    gn_db.add(st)
    await gn_db.commit()
    assert await gn.request_help(gn_db, st, owner_id="u1", speak=_speak_stub()) is None


# ═══════════════════════════════════════════════════════════════════
# execution_engine.py
# ═══════════════════════════════════════════════════════════════════

import app.core.execution_engine as ee
from app.core.concurrency import ConcurrencyWaitTimeout
from app.core.ioa_protocol import Performative, create_envelope
from app.core.sandbox import SandboxResult


class _FakeAiterResp:
    def __init__(self, chunks):
        self.chunks = chunks

    async def aiter_bytes(self):
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_read_response_json_ok_and_oversize(monkeypatch):
    assert await ee._read_response_json(_FakeAiterResp([b'{"a": "1"}'])) == {"a": "1"}
    monkeypatch.setattr(ee, "_MAX_AGENT_RESPONSE_BYTES", 2)
    with pytest.raises(ValueError):
        await ee._read_response_json(_FakeAiterResp([b"abcd"]))


def test_node_label_and_status_messages():
    st = SimpleNamespace(node_id="n1", id="s1", description="  实现登录接口  ")
    assert ee._node_label(st).startswith("n1(")
    assert ee._node_label(SimpleNamespace(node_id="", id="s1", description="")) == "s1"
    for status in ("ready", "unverified", "broken", "partial", "other"):
        assert isinstance(ee._status_message(status, 1, 2), str)


def test_collect_planned_skips_plan_and_bad_files():
    subtasks = [
        SimpleNamespace(
            node_id="n1", id="s1", description="计划",
            status="completed", output_data={"plan": "先做模型"},
        ),
        SimpleNamespace(
            node_id="n2", id="s2", description="坏文件",
            status="completed",
            output_data={"files": {
                "_language": "python", "empty.py": "  ",
                "../evil.py": "bad", "/abs.py": "bad",
                "ok.py": "print(1)",
            }},
        ),
        SimpleNamespace(
            node_id="n3", id="s3", description="冲突1", status="completed",
            output_data={"files": {"same.py": "a = 1"}},
        ),
        SimpleNamespace(
            node_id="n4", id="s4", description="冲突2", status="completed",
            output_data={"files": {"same.py": "a = 2"}},
        ),
        SimpleNamespace(
            node_id="n5", id="s5", description="代码", status="completed",
            output_data={"code": "print(2)", "language": "python"},
        ),
    ]
    planned, node_files = ee._collect_planned(subtasks)
    assert "ok.py" in planned and planned["ok.py"]["content"] == "print(1)"
    assert "empty.py" not in planned
    assert planned["same.py"].get("conflict") is True
    assert "n3" in planned["same.py"]["conflict_nodes"]
    assert "n5.py" in planned
    assert node_files["n2"] == ["ok.py"]


def test_collect_planned_tests_fallback_and_unknown_language():
    st = SimpleNamespace(
        node_id="n/1", id="s1", description="测试", status="completed",
        output_data={"tests": "def test_x(): pass", "language": "weird"},
    )
    planned, _ = ee._collect_planned([st])
    assert "n_1.py" in planned


@pytest.mark.asyncio
async def test_record_message_sync(db):
    ee._record_message_sync(
        db,
        {
            "msg_id": "m1", "session_id": "t1", "sender_id": "s",
            "receiver_id": "r", "performative": "REQUEST",
            "content": {"api_key": "secret-value", "x": 1},
        },
        in_reply_to="parent",
    )
    await db.commit()
    row = (await db.execute(select(Message).where(Message.msg_id == "m1"))).scalar_one()
    assert row.in_reply_to == "parent"
    assert row.content["x"] == 1
    assert row.content.get("api_key") != "secret-value"


@pytest.mark.asyncio
async def test_finish_subtask_and_set_state(db):
    task = Task(id="t-state", status="running", runtime_profile="flash")
    db.add(task)
    s1 = SubTask(id="s1", task_id="t-state", node_id="n1", status="pending")
    s2 = SubTask(id="s2", task_id="t-state", node_id="n2", status="cancelled")
    s3 = SubTask(id="s3", task_id="t-state", node_id="n3", status="pending")
    db.add_all([s1, s2, s3])
    await db.commit()

    assert await ee._finish_subtask(db, s1, "completed", completed_at=_now()) is True
    assert s1.status == "completed"
    assert await ee._finish_subtask(db, s2, "failed") is False
    await db.refresh(s2)
    assert s2.status == "cancelled"

    assert await ee._set_subtask_state(db, "s1", ("pending",), "running") is False
    assert await ee._set_subtask_state(db, "s3", ("pending",), "running") is True


@pytest.mark.asyncio
async def test_flush_subtask_output_branches(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)

    async with Session() as s:
        s.add(Task(id="t-flush", status="running", runtime_profile="flash",
                   dag_definition={"nodes": [{"node_id": "n1", "files": ["a.py"]}]}))
        s.add(SubTask(id="s-pending", task_id="t-flush", node_id="n1", status="pending"))
        s.add(SubTask(id="s-plan", task_id="t-flush", node_id="n-plan", status="completed",
                      output_data={"plan": "计划"}))
        s.add(SubTask(id="s-other", task_id="t-flush", node_id="n2", status="completed",
                      input_data={"files": ["a.py"]},
                      output_data={"files": {"a.py": "x = 1"}, "language": "python"}))
        s.add(SubTask(id="s-self", task_id="t-flush", node_id="n1", status="completed",
                      input_data={"files": ["b.py"]},
                      output_data={"files": {"b.py": "y = 2"}, "language": "python"}))
        await s.commit()

    async def missing(_a, _b):
        return None

    await ee._flush_subtask_output("t-flush", "does-not-exist")
    await ee._flush_subtask_output("t-flush", "s-pending")
    await ee._flush_subtask_output("t-flush", "s-plan")
    # 非独占文件：延迟到最终收敛
    await ee._flush_subtask_output("t-flush", "s-other")

    calls = []

    async def fake_persist(db, task, planned, phase="node"):
        calls.append((phase, planned))
        return {"skipped_conflicts": [{"path": "b.py"}]}

    monkeypatch.setattr(ee, "_persist_planned", fake_persist)
    await ee._flush_subtask_output("t-flush", "s-self")
    assert calls and calls[0][0] == "node"


@pytest.mark.asyncio
async def test_settle_aborted_project_branches(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)

    assert await ee._settle_aborted_project("missing") == {}

    async with Session() as s:
        s.add(Task(id="t-abort", status="running", runtime_profile="flash"))
        s.add(SubTask(id="s-abort", task_id="t-abort", node_id="n1", status="running"))
        await s.commit()

    assert await ee._settle_aborted_project("t-abort") == {}

    async with Session() as s:
        done = await s.get(SubTask, "s-abort")
        done.status = "completed"
        await s.commit()

    finalized = []

    async def fake_finalize(db, task, outcome):
        finalized.append(outcome)
        return {"status": "partial"}

    monkeypatch.setattr(ee, "_finalize_project", fake_finalize)
    result = await ee._settle_aborted_project("t-abort")
    assert result == {"status": "partial"}
    assert finalized == ["failed"]
    async with Session() as s:
        task = await s.get(Task, "t-abort")
        task.status = "cancelled"
        await s.commit()
    assert (await ee._settle_aborted_project("t-abort"))["status"] == "partial"
    assert finalized[-1] == "cancelled"

    async def boom(*args, **kwargs):
        raise RuntimeError("finalize down")

    monkeypatch.setattr(ee, "_finalize_project", boom)
    assert await ee._settle_aborted_project("t-abort") == {}


async def _seed_finalize(Session, tmp_path, monkeypatch, subtasks, entry_points):
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-fin", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-fin", user_input="用户服务", project_id="p-fin",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(
            id="t-fin", intent_id="i-fin", status="completed", runtime_profile="flash",
            dag_definition={"project": {"language": "python", "entry_points": entry_points}},
        ))
        for st in subtasks:
            s.add(st)
        await s.commit()


@pytest.mark.asyncio
async def test_finalize_missing_entry_files(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    st = SubTask(
        id="s-fin", task_id="t-fin", node_id="n1", status="completed",
        description="节点1", input_data={"files": ["app/main.py"]},
        output_data={"files": {"app/model.py": "X = 1"}, "language": "python"},
    )
    await _seed_finalize(Session, tmp_path, monkeypatch, [st], ["app/main.py"])

    async def fake_verify(*args, **kwargs):
        return SandboxResult(ok=True, language="python", verified=True)

    monkeypatch.setattr("app.core.sandbox.verify_project", fake_verify)
    async with Session() as s:
        task = await s.get(Task, "t-fin")
        result = await ee._finalize_project(s, task, "completed")
        project = await s.get(Project, "p-fin")
    assert result["status"] == "broken"
    assert result["missing_entries"] == ["app/main.py"]
    assert "n1" in result["broken_nodes"]
    assert "入口文件" in project.status_detail["message"]


@pytest.mark.asyncio
async def test_finalize_unverified_and_legacy_broken(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    st = SubTask(
        id="s-fin2", task_id="t-fin", node_id="n1", status="completed",
        description="节点1", input_data={"files": []},
        output_data={"files": {"a.py": "X = 1"}, "language": "python"},
    )
    await _seed_finalize(Session, tmp_path, monkeypatch, [st], [])

    async def fake_verify(*args, **kwargs):
        return SandboxResult(
            ok=True, language="python", verified=True,
            degraded=["未做类型检查"], broken_files=["legacy.py"],
        )

    monkeypatch.setattr("app.core.sandbox.verify_project", fake_verify)
    async with Session() as s:
        task = await s.get(Task, "t-fin")
        result = await ee._finalize_project(s, task, "completed")
        project = await s.get(Project, "p-fin")
    assert result["status"] == "unverified"
    assert result["legacy_broken"] == ["legacy.py"]
    assert project.status_detail["legacy_broken_files"] == ["legacy.py"]


@pytest.mark.asyncio
async def test_finalize_conflicting_files_marks_broken(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    a = SubTask(id="sa", task_id="t-fin", node_id="n1", status="completed",
                description="a", output_data={"files": {"same.py": "a = 1"}})
    b = SubTask(id="sb", task_id="t-fin", node_id="n2", status="completed",
                description="b", output_data={"files": {"same.py": "a = 2"}})
    await _seed_finalize(Session, tmp_path, monkeypatch, [a, b], [])

    async def fake_verify(*args, **kwargs):
        return SandboxResult(ok=True, language="python", verified=True)

    monkeypatch.setattr("app.core.sandbox.verify_project", fake_verify)
    async with Session() as s:
        task = await s.get(Task, "t-fin")
        result = await ee._finalize_project(s, task, "completed")
        project = await s.get(Project, "p-fin")
    assert result["status"] == "broken"
    assert set(result["broken_nodes"]) == {"n1", "n2"}
    assert result["conflict_paths"] == ["same.py"]
    assert project.status_detail["conflict_files"] == ["same.py"]


@pytest.mark.asyncio
async def test_repair_broken_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    async with Session() as s:
        s.add(Task(id="t-rep", status="completed", runtime_profile="flash"))
        s.add(SubTask(id="r1", task_id="t-rep", node_id="n1", status="completed",
                      description="n1", input_data={"files": ["a.py"]},
                      output_data={"files": {"a.py": "x"}}))
        await s.commit()

    async with Session() as s:
        assert await ee._repair_broken_nodes(s, "t-rep", "", ["nope"], {}) is False

    async def fake_exec(task_id, sid, owner_id=""):
        async with Session() as inner:
            row = await inner.get(SubTask, sid)
            row.status = "completed"
            await inner.commit()

    monkeypatch.setattr(ee, "_execute_subtask_isolated", fake_exec)
    async with Session() as s:
        ok = await ee._repair_broken_nodes(
            s, "t-rep", "", ["n1"],
            {"stages": [{"errors": ["a.py: syntax error"]}]},
        )
    assert ok is True


@pytest.mark.asyncio
async def test_save_code_to_project_branches(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    async with Session() as s:
        s.add(Task(id="t-save", status="completed", runtime_profile="flash",
                   dag_definition={"project": {"language": "python"}}))
        s.add(SubTask(id="s-save", task_id="t-save", node_id="n1", status="completed",
                      output_data={"plan": "计划"}))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-save")
        await ee._save_code_to_project(s, task)  # 无产物直接返回

    async with Session() as s:
        st = await s.get(SubTask, "s-save")
        st.output_data = {"files": {"a.py": "X = 1"}}
        await s.commit()

    calls = []

    async def fake_persist(db, task, planned, phase="node"):
        calls.append(phase)
        return {}

    monkeypatch.setattr(ee, "_persist_planned", fake_persist)
    async with Session() as s:
        task = await s.get(Task, "t-save")
        await ee._save_code_to_project(s, task)
    assert calls == ["final"]


@pytest.mark.asyncio
async def test_run_with_cancel_complete_and_cancelled(monkeypatch):
    async def hb(*args, **kwargs):
        return True

    monkeypatch.setattr(ee, "touch_task_heartbeat", hb)

    async def ok():
        return "done"

    assert await ee._run_with_cancel(ok(), "t1", poll_interval=0.01) == "done"

    async def never():
        await asyncio.sleep(5)

    async def cancelled(*args, **kwargs):
        return True

    monkeypatch.setattr(ee, "check_cancellation", cancelled)
    with pytest.raises(ee.TaskCancelledError):
        await ee._run_with_cancel(never(), "t1", poll_interval=0.01)


class _FakeStreamResp:
    def __init__(self, status=200, lines=None):
        self.status_code = status
        self.lines = lines or []

    def raise_for_status(self):
        if self.status_code >= 400 and self.status_code not in (404, 405):
            raise RuntimeError("http error")

    async def aiter_lines(self):
        for line in self.lines:
            yield line


class _FakeStreamClient:
    response = _FakeStreamResp()

    def __init__(self, *args, **kwargs):
        pass

    def stream(self, *args, **kwargs):
        return _async_ctx(_FakeStreamClient.response)


@pytest.mark.asyncio
async def test_stream_via_agent_variants(monkeypatch):
    published = []

    async def fake_publish(task_id, subtask_id, delta):
        published.append(delta)

    monkeypatch.setattr("app.core.redis_client.publish_subtask_stream", fake_publish)
    headers = {}

    _FakeStreamClient.response = _FakeStreamResp(status=404)
    assert await ee.stream_via_agent(_FakeStreamClient(), "http://a", headers, {}) is None

    _FakeStreamClient.response = _FakeStreamResp(lines=[
        "event: delta", 'data: {"text": "你好"}', "",
        "event: result", 'data: {"performative": "INFORM"}', "",
    ])
    result = await ee.stream_via_agent(_FakeStreamClient(), "http://a", headers, {})
    assert result == {"performative": "INFORM"}
    assert published == ["你好"]

    _FakeStreamClient.response = _FakeStreamResp(lines=[
        "event: delta", "data: plain-text", "", "event: error", 'data: {"error": "x"}', "",
    ])
    assert await ee.stream_via_agent(_FakeStreamClient(), "http://a", headers, {}) == {"error": "x"}

    monkeypatch.setattr(ee, "_MAX_AGENT_RESPONSE_BYTES", 3)
    _FakeStreamClient.response = _FakeStreamResp(lines=["data: 123456"])
    with pytest.raises(ValueError):
        await ee.stream_via_agent(_FakeStreamClient(), "http://a", headers, {})


# ─── _execute_subtask ────────────────────────────────────────────────

async def _prepare_subtask(Session, *, status="pending", agent_owner=None, agent_id=None):
    async with Session() as s:
        s.add(Task(id="t-exec", status="running", runtime_profile="flash",
                   dag_definition={"nodes": []}))
        st = SubTask(
            id="s-exec", task_id="t-exec", node_id="n1", description="实现登录接口",
            status=status, agent_id=agent_id,
            input_data={"agent_type": "code_agent", "task": "做登录", "files": []},
        )
        s.add(st)
        if agent_id:
            s.add(Agent(
                id=agent_id, name="Agent", type="code_agent", endpoint="http://agent",
                status="online", capabilities=[], owner_id=agent_owner,
            ))
        await s.commit()
    return st.id


def _patch_exec_deps(monkeypatch, output=None, validation=None):
    events = []

    async def fake_cancel(task_id):
        return False

    async def fake_publish(*args, **kwargs):
        events.append((args, kwargs))
        return 0

    async def fake_skill(*args, **kwargs):
        return ""

    async def fake_existing(*args, **kwargs):
        return {}

    async def fake_inventory(*args, **kwargs):
        return []

    async def fake_flush(*args, **kwargs):
        return None

    def fake_schedule(*args, **kwargs):
        events.append(("evidence", kwargs))

    async def fake_cfg(*args, **kwargs):
        return None

    async def fake_attempt(*args, **kwargs):
        return None

    class Validation:
        passed = True
        errors = []
        warnings = []

    if validation is not None:
        Validation = validation

    async def fake_validate(*args, **kwargs):
        return Validation()

    async def fake_set_busy(*args, **kwargs):
        events.append(("busy", args))

    async def fake_set_online(*args, **kwargs):
        events.append(("online", args))

    async def fake_set_error(*args, **kwargs):
        events.append(("error", args))

    monkeypatch.setattr(ee, "check_cancellation", fake_cancel)
    monkeypatch.setattr(ee, "publish_subtask_status", fake_publish)
    monkeypatch.setattr(ee, "get_skills_system_prompt", fake_skill)
    monkeypatch.setattr(ee, "_load_existing_project_files", fake_existing)
    monkeypatch.setattr(ee, "_project_inventory", fake_inventory)
    monkeypatch.setattr(ee, "_flush_subtask_output", fake_flush)
    monkeypatch.setattr(ee, "_schedule_evidence_index", fake_schedule)
    monkeypatch.setattr(ee, "resolve_agent_config_by_id", fake_cfg)
    monkeypatch.setattr(ee, "resolve_registered_agent_config", fake_cfg)
    monkeypatch.setattr(ee, "validate_execution_result", fake_validate)
    monkeypatch.setattr(ee, "set_agent_busy", fake_set_busy)
    monkeypatch.setattr(ee, "set_agent_online", fake_set_online)
    monkeypatch.setattr(ee, "set_agent_error", fake_set_error)
    monkeypatch.setattr("app.core.agent_metrics.record_attempt", fake_attempt)

    async def fake_healing(**_kwargs):
        return output if output is not None else {"files": {"a.py": "X = 1"}}

    return events, fake_healing


@pytest.mark.asyncio
async def test_execute_subtask_early_cancel(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, _ = _patch_exec_deps(monkeypatch)

    async def cancelled(task_id):
        return True

    monkeypatch.setattr(ee, "check_cancellation", cancelled)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "cancelled"
    assert any("cancelled" in str(e) for e in events)


@pytest.mark.asyncio
async def test_execute_subtask_state_already_moved(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, status="cancelled")
    _patch_exec_deps(monkeypatch)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_subtask_success_without_agent(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "completed"
        assert row.output_data["files"] == {"a.py": "X = 1"}
    assert any(e[0] == "evidence" for e in events if isinstance(e, tuple))


@pytest.mark.asyncio
async def test_execute_subtask_scope_violation(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_owner="u1", agent_id="ag1")
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u2")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "completed"
        assert row.agent_id is None


@pytest.mark.asyncio
async def test_execute_subtask_validation_failure(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)

    class BadValidation:
        passed = False
        errors = ["结构不对"]
        warnings = []

    events, fake_healing = _patch_exec_deps(monkeypatch, validation=BadValidation)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "failed"
        assert "结构不对" in (row.error_message or "")


@pytest.mark.asyncio
async def test_execute_subtask_task_cancelled_error(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_owner=None, agent_id="ag-cancel")
    events, _ = _patch_exec_deps(monkeypatch)

    async def cancelled_healing(**_kwargs):
        raise sh.TaskCancelledError("cancelled")

    monkeypatch.setattr(ee, "self_healing_execute", cancelled_healing)
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "cancelled"
    assert any(e[0] == "online" for e in events if isinstance(e, tuple))


@pytest.mark.asyncio
async def test_execute_subtask_generic_exception(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-err")
    events, _ = _patch_exec_deps(monkeypatch)

    async def boom(**_kwargs):
        raise ValueError("agent exploded")

    monkeypatch.setattr(ee, "self_healing_execute", boom)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "failed"
        assert "agent exploded" in row.error_message
    assert any(e[0] == "error" for e in events if isinstance(e, tuple))


@pytest.mark.asyncio
async def test_execute_subtask_cancel_after_healing(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    calls = {"n": 0}

    async def cancel_second(task_id):
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(ee, "check_cancellation", cancel_second)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_subtask_verifying_blocked(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)

    async def blocked(*args, **kwargs):
        return False

    monkeypatch.setattr(ee, "_set_subtask_state", blocked)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "running"


@pytest.mark.asyncio
async def test_execute_subtask_finish_blocked_by_cancel(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)

    async def blocked(*args, **kwargs):
        return False

    monkeypatch.setattr(ee, "_finish_subtask", blocked)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    assert any("cancelled" in str(e) for e in events)


@pytest.mark.asyncio
async def test_execute_subtask_cancel_after_validation(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    calls = {"n": 0}

    async def cancel_third(task_id):
        calls["n"] += 1
        return calls["n"] >= 3

    monkeypatch.setattr(ee, "check_cancellation", cancel_third)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        # 取消分支只发布事件、不覆盖 cancel 端点写入的终态
        assert (await s.get(SubTask, sid)).status == "verifying"
    assert any("cancelled" in str(e) for e in events)


# ─── 真实自愈链路：_dispatch_to_agent / _llm_fallback ─────────────────

class _FakeAgentResp:
    def __init__(self, payload):
        self.payload = payload
        self.status_code = 200
        self.content = json.dumps(payload).encode()

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        yield json.dumps(self.payload).encode()

    def json(self):
        return self.payload


class _FakeAgentClient:
    response = None
    error = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        if _FakeAgentClient.error is not None:
            raise _FakeAgentClient.error
        return _FakeAgentClient.response


@pytest.mark.asyncio
async def test_execute_subtask_dispatch_to_agent_success(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-disp")
    events, _ = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee.httpx, "AsyncClient", _FakeAgentClient)

    from app.config import settings
    monkeypatch.setattr(settings, "agent_stream_enabled", False)
    monkeypatch.setattr(settings, "agent_task_token", "")

    async def no_agents(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", no_agents)
    payload = create_envelope(
        sender_id="ag-disp", receiver_id="orchestrator-01", session_id="t-exec",
        performative=Performative.INFORM,
        content={"result": {"files": {"a.py": "print(1)"}}},
    )
    _FakeAgentClient.response = _FakeAgentResp(payload)
    _FakeAgentClient.error = None

    # 技能 + 模型代理 + 流式路径 + 专属令牌解密失败
    async def skill(*args, **kwargs):
        return "技能文本" * 5

    monkeypatch.setattr(ee, "get_skills_system_prompt", skill)
    cfg = SimpleNamespace(model="m1", provider="openai")

    async def cfg_by_id(db, agent_id, owner_id=None):
        return cfg

    monkeypatch.setattr(ee, "resolve_agent_config_by_id", cfg_by_id)
    monkeypatch.setattr("app.core.llm_token.create_agent_llm_token", lambda *a: "tok")
    monkeypatch.setattr(settings, "agent_stream_enabled", True)

    async def fake_stream(*args, **kwargs):
        return None

    monkeypatch.setattr(ee, "stream_via_agent", fake_stream)

    def bad_decrypt(value):
        raise ValueError("bad token")

    monkeypatch.setattr("app.schemas.agent.decrypt_api_key", bad_decrypt)
    async with Session() as s:
        agent = await s.get(Agent, "ag-disp")
        agent.auth_token_enc = "enc"
        await s.commit()

    await sh.get_circuit_breaker().reset("ag-disp")
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "completed"
        assert row.output_data["files"] == {"a.py": "print(1)"}


@pytest.mark.asyncio
async def test_execute_subtask_llm_fallback_path(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-llm")
    events, _ = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee.httpx, "AsyncClient", _FakeAgentClient)
    _FakeAgentClient.error = RuntimeError("agent down")

    async def no_agents(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", no_agents)
    monkeypatch.setattr(ee, "resolve_model_config", lambda agent: None)
    cfg = SimpleNamespace(model="m1", provider="openai", api_format="openai_chat")

    async def first_cfg(db, owner_id=None):
        return cfg

    monkeypatch.setattr(ee, "resolve_first_agent_config", first_cfg)

    async def fake_chat(config, messages, temperature=0.3, **kwargs):
        return "```python\nprint(42)\n```"

    monkeypatch.setattr(ee, "chat_completion_with_config", fake_chat)

    async def fake_help(db, subtask, owner_id="", failed_agent_ids=None, reason="", speak=None):
        return SimpleNamespace(id="ghost", name="Ghost")

    monkeypatch.setattr("app.core.group_negotiation.request_help", fake_help)
    cancel_calls = []

    async def fake_cancel(agent, task_id):
        cancel_calls.append(agent.id)

    monkeypatch.setattr(ee, "_cancel_agent_task", fake_cancel)
    async with Session() as s:
        s.add(Agent(id="ghost", name="Ghost", type="code_agent",
                    endpoint="http://ghost", status="online", capabilities=[]))
        st = await s.get(SubTask, sid)
        st.acceptance = ["接口可用"]
        st.input_data = {**st.input_data, "team_mode": "im_group"}
        await s.commit()

    await sh.get_circuit_breaker().reset("ag-llm")
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "completed"
        assert "print(42)" in json.dumps(row.output_data)
    assert cancel_calls == ["ghost"]


@pytest.mark.asyncio
async def test_execute_subtask_llm_no_config_fails(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-nocfg")
    events, _ = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee.httpx, "AsyncClient", _FakeAgentClient)
    _FakeAgentClient.error = RuntimeError("agent down")

    async def no_agents(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", no_agents)
    monkeypatch.setattr(ee, "resolve_model_config", lambda agent: None)

    async def no_cfg(db, owner_id=None):
        raise RuntimeError("未找到可用模型配置")

    monkeypatch.setattr(ee, "resolve_first_agent_config", no_cfg)

    async def no_help(*args, **kwargs):
        return None

    monkeypatch.setattr("app.core.group_negotiation.request_help", no_help)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        st.input_data = {**st.input_data, "team_mode": "im_group"}
        await s.commit()

    await sh.get_circuit_breaker().reset("ag-nocfg")
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "failed"
        assert "未找到可用模型配置" in (row.error_message or "")


# ─── 辅助函数：_fail_task / gate / isolated / negotiate / 通知 ─────────

@pytest.mark.asyncio
async def test_fail_task_marks_task_subtask_and_agent(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-fail", status="running", runtime_profile="pro"))
        s.add(SubTask(id="sf1", task_id="t-fail", node_id="n1", status="running", agent_id="ag1"))
        s.add(SubTask(id="sf2", task_id="t-fail", node_id="n2", status="cancelled", agent_id="ag1"))
        s.add(Agent(id="ag1", name="A", type="code_agent", endpoint="http://a",
                    status="busy", capabilities=[],
                    # 心跳新鲜才会被放回 online（否则说明进程已掉线）
                    last_heartbeat=utcnow()))
        await s.commit()

    published = []

    async def fake_pub(*args, **kwargs):
        published.append((args, kwargs))

    monkeypatch.setattr(ee, "publish_task_status", fake_pub)
    monkeypatch.setattr(ee, "publish_subtask_status", fake_pub)
    await ee._fail_task("t-fail", "boom")
    async with Session() as s:
        task = await s.get(Task, "t-fail")
        assert task.status == "failed"
        assert task.state_version == 1
        assert (await s.get(SubTask, "sf1")).status == "failed"
        assert (await s.get(SubTask, "sf2")).status == "cancelled"
        assert (await s.get(Agent, "ag1")).status == "online"
    assert published


@pytest.mark.asyncio
async def test_fail_task_exception_swallowed(sqlite_db, monkeypatch):
    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("db down")

    monkeypatch.setattr("app.db.async_session", BrokenFactory())
    await ee._fail_task("t-x", "boom")


@pytest.mark.asyncio
async def test_fail_subtask_on_gate_timeout(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-gate", status="running"))
        s.add(SubTask(id="sg", task_id="t-gate", node_id="n1", status="waiting"))
        s.add(SubTask(id="sg2", task_id="t-gate", node_id="n2", status="completed"))
        await s.commit()
    published = []

    async def fake_pub(*args, **kwargs):
        published.append(args)

    monkeypatch.setattr(ee, "publish_subtask_status", fake_pub)
    await ee._fail_subtask_on_gate_timeout("missing", "busy")
    await ee._fail_subtask_on_gate_timeout("sg", "busy")
    await ee._fail_subtask_on_gate_timeout("sg2", "busy")
    async with Session() as s:
        assert (await s.get(SubTask, "sg")).status == "failed"
        assert (await s.get(SubTask, "sg2")).status == "completed"
    assert published


@pytest.mark.asyncio
async def test_execute_subtask_isolated_slots(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-iso", status="running"))
        s.add(SubTask(id="si", task_id="t-iso", node_id="n1", status="pending"))
        await s.commit()

    called = []

    async def fake_execute(session, subtask, by_node, owner_id):
        called.append(subtask.id)

    monkeypatch.setattr(ee, "_execute_subtask", fake_execute)
    monkeypatch.setattr(ee, "touch_task_heartbeat", lambda *a, **k: _async_noop(None, None))
    await ee._execute_subtask_isolated("t-iso", "si", "u1")
    assert called == ["si"]

    # 排队超时 → 标记失败
    failed = []

    monkeypatch.setattr(ee, "subtask_slot", lambda **kwargs: _async_ctx(None))

    async def fake_fail(subtask_id, reason):
        failed.append((subtask_id, reason))

    monkeypatch.setattr(ee, "_fail_subtask_on_gate_timeout", fake_fail)

    class RaisingSlot:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            raise ConcurrencyWaitTimeout("too busy")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(ee, "subtask_slot", lambda **kwargs: RaisingSlot())
    await ee._execute_subtask_isolated("t-iso", "si", "u1")
    assert failed and failed[0][0] == "si"


@pytest.mark.asyncio
async def test_negotiate_team_for_level_swallows_failure(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    async with Session() as s:
        task = Task(id="t-neg", status="running",
                    dag_definition={"team": {"mode": "im_group"}})
        st = SubTask(id="sn", task_id="t-neg", node_id="n1", status="pending")
        s.add_all([task, st])
        await s.commit()

        async def boom(*args, **kwargs):
            raise RuntimeError("negotiation down")

        monkeypatch.setattr("app.core.group_negotiation.negotiate_level", boom)
        await ee._negotiate_team_for_level(s, task, 0, [st], "u1")
        assert st.node_id == "n1"

        # central 模式直接返回
        task.dag_definition = {"team": {"mode": "central"}}
        await ee._negotiate_team_for_level(s, task, 0, [st], "u1")


@pytest.mark.asyncio
async def test_cancel_agent_task_variants(monkeypatch):
    await ee._cancel_agent_task(SimpleNamespace(endpoint="", auth_token_enc=""), "t1")

    posted = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            posted.append((url, json, headers))
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(ee.httpx, "AsyncClient", FakeClient)
    from app.config import settings
    monkeypatch.setattr(settings, "agent_task_token", "tok")
    await ee._cancel_agent_task(SimpleNamespace(endpoint="http://a", auth_token_enc=""), "t1")
    assert posted and posted[0][2]["X-Agent-Token"] == "tok"

    def bad_decrypt(value):
        raise ValueError("bad")

    monkeypatch.setattr("app.schemas.agent.decrypt_api_key", bad_decrypt)
    await ee._cancel_agent_task(SimpleNamespace(endpoint="http://a", auth_token_enc="enc"), "t1")


@pytest.mark.asyncio
async def test_schedule_evidence_index_success_and_errors(monkeypatch):
    calls = []

    async def fake_ingest(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ee, "ingest_evidence", fake_ingest)
    ee._schedule_evidence_index("code_agent", "desc", {"a": 1}, "t1", "u1")
    await asyncio.sleep(0.05)
    assert calls

    async def boom(**kwargs):
        raise RuntimeError("rag down")

    monkeypatch.setattr(ee, "ingest_evidence", boom)
    ee._schedule_evidence_index("code_agent", "desc", {}, "t2", "u1")
    await asyncio.sleep(0.05)

    async def slow(**kwargs):
        await asyncio.sleep(0.2)

    monkeypatch.setattr(ee, "ingest_evidence", slow)
    monkeypatch.setattr(ee, "EVIDENCE_INDEX_TIMEOUT_SECONDS", 0.01)
    ee._schedule_evidence_index("code_agent", "desc", {}, "t3", "u1")
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_notify_terminal_swallows_error(monkeypatch):
    async def ok(db, task, status):
        return None

    monkeypatch.setattr("app.services.email_notifier.notify_task_terminal", ok)
    await ee._notify_terminal(None, SimpleNamespace(id="t1"), "completed")

    async def boom(db, task, status):
        raise RuntimeError("smtp down")

    monkeypatch.setattr("app.services.email_notifier.notify_task_terminal", boom)
    await ee._notify_terminal(None, SimpleNamespace(id="t1"), "failed")


# ─── execute_task ────────────────────────────────────────────────────

def _one_node_dag():
    return {"nodes": [{
        "node_id": "n1", "agent_type": "code_agent", "description": "生成代码",
        "dependencies": [], "files": [], "priority": 3, "acceptance": [],
    }], "edges": []}


async def _seed_exec(sqlite_db, *, status="pending", dag=None, subtask_status="pending"):
    engine, Session = sqlite_db
    async with Session() as s:
        s.add(Task(id="t-run", status=status, runtime_profile="flash",
                   dag_definition=dag if dag is not None else _one_node_dag()))
        s.add(SubTask(id="s-run", task_id="t-run", node_id="n1", status=subtask_status,
                      description="生成代码", dependencies=[],
                      input_data={"agent_type": "code_agent", "files": []}))
        await s.commit()
    return Session


def _patch_execute_task(monkeypatch, Session, *, isolated=None, finalize=None,
                        cancel=None, settle=None, events=None):
    events = events if events is not None else {}

    async def acquire_lock(*args, **kwargs):
        return "lock-token"

    async def noop(*args, **kwargs):
        return None

    async def fake_publish(task_id, status, extra=None):
        events.setdefault("statuses", []).append(status)
        return 0

    async def fake_heartbeat(*args, **kwargs):
        return True

    async def fake_settle(task_id):
        events["settled"] = task_id
        return {}

    async def fake_finalize(db, task, outcome):
        events.setdefault("finalize", []).append(outcome)
        return {"status": "ready"}

    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(ee, "acquire_lock", acquire_lock)
    monkeypatch.setattr(ee, "release_lock", noop)
    monkeypatch.setattr(ee, "clear_cancellation", noop)
    monkeypatch.setattr(ee, "clear_task_heartbeat", noop)
    monkeypatch.setattr(ee, "touch_task_heartbeat", fake_heartbeat)
    monkeypatch.setattr(ee, "publish_task_status", fake_publish)
    monkeypatch.setattr(ee, "publish_subtask_status", noop)
    monkeypatch.setattr(ee, "check_cancellation", cancel or (lambda *_a, **_k: _async_false()))
    monkeypatch.setattr(ee, "_settle_aborted_project", settle or fake_settle)
    monkeypatch.setattr(ee, "_finalize_project", finalize or fake_finalize)
    monkeypatch.setattr(ee, "_notify_terminal", noop)

    if isolated is not None:
        monkeypatch.setattr(ee, "_execute_subtask_isolated", isolated)
    return events


async def _async_false(*args, **kwargs):
    return False


def _isolated_setting(Session, status=None, set_task_status=None):
    async def fake(task_id, sid, owner_id=""):
        async with Session() as s:
            st = await s.get(SubTask, sid)
            if status:
                st.status = status
            if set_task_status:
                task = await s.get(Task, task_id)
                task.status = set_task_status
            await s.commit()

    return fake


@pytest.mark.asyncio
async def test_execute_task_not_found(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    _patch_execute_task(monkeypatch, Session)
    assert await ee.execute_task("missing") == {"error": "task not found"}


@pytest.mark.asyncio
async def test_execute_task_wrong_status(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db, status="completed")
    _patch_execute_task(monkeypatch, Session)
    result = await ee.execute_task("t-run")
    assert result == {"error": "task status is completed, cannot start"}


@pytest.mark.asyncio
async def test_execute_task_lock_not_acquired(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    _patch_execute_task(monkeypatch, Session)

    async def no_lock(*args, **kwargs):
        return None

    monkeypatch.setattr(ee, "acquire_lock", no_lock)
    assert await ee.execute_task("t-run") == {"error": "task is already being executed"}


@pytest.mark.asyncio
async def test_execute_task_invalid_dag(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    dag = {"nodes": [
        {"node_id": "n1", "agent_type": "code_agent", "description": "a", "dependencies": ["n2"]},
        {"node_id": "n2", "agent_type": "code_agent", "description": "b", "dependencies": ["n1"]},
    ], "edges": []}
    await _seed_exec(sqlite_db, dag=dag)
    _patch_execute_task(monkeypatch, Session)
    result = await ee.execute_task("t-run")
    assert "invalid DAG" in result["error"]
    async with Session() as s:
        assert (await s.get(Task, "t-run")).status == "failed"


@pytest.mark.asyncio
async def test_execute_task_no_executable_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db, dag={"nodes": [], "edges": []})
    events = _patch_execute_task(monkeypatch, Session)
    assert await ee.execute_task("t-run") == {"error": "task has no executable subtasks"}
    assert "settled" in events


@pytest.mark.asyncio
async def test_execute_task_cancelled_at_level_start(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)

    async def always_cancel(*args, **kwargs):
        return True

    _patch_execute_task(monkeypatch, Session, cancel=always_cancel)
    assert await ee.execute_task("t-run") == {"status": "cancelled"}
    async with Session() as s:
        assert (await s.get(Task, "t-run")).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_task_failed_subtask_blocks_followers(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="failed")
    )
    assert await ee.execute_task("t-run") == {"status": "failed"}
    async with Session() as s:
        assert (await s.get(Task, "t-run")).status == "failed"


@pytest.mark.asyncio
async def test_execute_task_subtask_cancelled(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="cancelled")
    )
    assert await ee.execute_task("t-run") == {"status": "cancelled"}
    async with Session() as s:
        assert (await s.get(Task, "t-run")).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_task_completed(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    events = _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="completed")
    )
    assert await ee.execute_task("t-run") == {"status": "completed"}
    assert events["finalize"] == ["completed"]


@pytest.mark.asyncio
async def test_execute_task_preclaimed_running(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db, status="running")

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="completed")
    )
    assert await ee.execute_task("t-run", preclaimed=True) == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_task_repairs_broken_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    repaired = []

    async def fake_finalize(db, task, outcome):
        return {"status": "broken", "broken_nodes": ["n1"], "verify": {}}

    async def fake_repair(db, task_id, owner_id, node_ids, verify):
        repaired.append(list(node_ids))
        return True

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", True)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="completed"),
        finalize=fake_finalize,
    )
    monkeypatch.setattr(ee, "_repair_broken_nodes", fake_repair)
    assert await ee.execute_task("t-run") == {"status": "completed"}
    assert repaired == [["n1"]]


@pytest.mark.asyncio
async def test_execute_task_final_status_failed_when_not_all_done(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    _patch_execute_task(monkeypatch, Session, isolated=_isolated_setting(Session))
    assert await ee.execute_task("t-run") == {"status": "failed"}


@pytest.mark.asyncio
async def test_execute_task_finalize_exception_keeps_success(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)

    async def boom(db, task, outcome):
        raise RuntimeError("disk full")

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="completed"),
        finalize=boom,
    )
    assert await ee.execute_task("t-run") == {"status": "completed"}


@pytest.mark.asyncio
async def test_execute_task_exception_marks_failed(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    failed = []

    async def boom(task_id, sid, owner_id=""):
        raise RuntimeError("worker crash")

    async def fake_fail(task_id, reason):
        failed.append((task_id, reason))

    events = _patch_execute_task(monkeypatch, Session, isolated=boom)
    monkeypatch.setattr(ee, "_fail_task", fake_fail)
    result = await ee.execute_task("t-run")
    assert "worker crash" in result["error"]
    assert failed and "worker crash" in failed[0][1]
    assert "settled" in events


@pytest.mark.asyncio
async def test_execute_task_final_cancel_refresh(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)
    calls = {"n": 0}

    async def cancel_at_end(task_id):
        calls["n"] += 1
        return calls["n"] >= 3

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session,
        isolated=_isolated_setting(Session, status="completed"),
        cancel=cancel_at_end,
    )
    assert await ee.execute_task("t-run") == {"status": "cancelled"}


@pytest.mark.asyncio
async def test_execute_task_io_group_closed_in_finally(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    dag = _one_node_dag()
    dag["team"] = {"mode": "im_group"}
    await _seed_exec(sqlite_db, dag=dag)
    closed = []

    async def no_negotiate(*args, **kwargs):
        return None

    async def fake_close(task_id, status="closed"):
        closed.append(task_id)

    monkeypatch.setattr(ee, "_negotiate_team_for_level", no_negotiate)
    monkeypatch.setattr("app.core.group_negotiation.close_task_group", fake_close)

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session, isolated=_isolated_setting(Session, status="completed")
    )
    assert await ee.execute_task("t-run") == {"status": "completed"}
    assert closed == ["t-run"]


# ─── 第二轮补充：落盘 / 收敛 / 调度分支 ─────────────────────────────

def _slot(content, owners=None, nodes=None):
    return {
        "content": content, "language": "python",
        "owners": owners or ["n1"], "nodes": nodes or ["n1"],
    }


@pytest.mark.asyncio
async def test_persist_planned_merge_prune_and_syntax(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-persist", name="demo", files=[
            {"path": "old.py", "node": "n1", "size": 5}, "junk",
        ], file_count=2, total_size=5))
        s.add(Intent(id="i-persist", user_input="用户服务", project_id="p-persist",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-persist", intent_id="i-persist", status="running",
                   runtime_profile="flash"))
        await s.commit()

    project_dir = tmp_path / "projects" / "p-persist"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "old.py").write_text("old", encoding="utf-8")

    planned = {
        "requirements.txt": _slot("fastapi==0.1"),
        "bad.py": _slot("def broken(:\n"),
        "multi.py": _slot("x = 1", owners=["n1", "n2"], nodes=["n1", "n2"]),
        "fresh.py": _slot("y = 2"),
    }
    async with Session() as s:
        task = await s.get(Task, "t-persist")
        out = await ee._persist_planned(s, task, planned, phase="node")
        project = await s.get(Project, "p-persist")
    written = {i["path"]: i for i in out["written"]}
    assert written["bad.py"]["valid"] is False
    assert written["multi.py"].get("conflict") is True
    assert project.status == "building"
    assert not (project_dir / "old.py").exists()  # 旧产物被清理
    paths = {i.get("path") for i in project.files if isinstance(i, dict)}
    assert "old.py" not in paths and "junk" not in str(paths)

    # 第二轮：依赖清单与已有内容合并
    async with Session() as s:
        task = await s.get(Task, "t-persist")
        await ee._persist_planned(s, task, {"requirements.txt": _slot("flask==3")}, phase="final")
    merged = (project_dir / "requirements.txt").read_text(encoding="utf-8")
    assert "fastapi" in merged and "flask" in merged


@pytest.mark.asyncio
async def test_persist_planned_quota_exceeded(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-q", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-q", user_input="x", project_id="p-q",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-q", intent_id="i-q", status="running", runtime_profile="flash"))
        await s.commit()

    from app.services.storage_quota import StorageQuotaExceeded

    async def over(db, owner_id, incoming):
        raise StorageQuotaExceeded(0, 0, incoming)

    monkeypatch.setattr("app.services.storage_quota.assert_within_quota", over)

    async def bad_rollback():
        raise RuntimeError("rollback down")

    async with Session() as s:
        task = await s.get(Task, "t-q")
        monkeypatch.setattr(s, "rollback", bad_rollback)
        with pytest.raises(StorageQuotaExceeded):
            await ee._persist_planned(s, task, {"a.py": _slot("x = 1")})


@pytest.mark.asyncio
async def test_finalize_no_artifacts_and_project_missing(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Task(id="t-empty", intent_id="i-missing", status="completed",
                   runtime_profile="flash"))
        s.add(SubTask(id="s-empty", task_id="t-empty", node_id="n1", status="completed",
                      output_data={"plan": "计划"}))
        await s.commit()
    async with Session() as s:
        task = await s.get(Task, "t-empty")
        assert (await ee._finalize_project(s, task, "completed"))["status"] == ""

    async with Session() as s:
        task = await s.get(Task, "t-empty")
        st = await s.get(SubTask, "s-empty")
        st.output_data = {"files": {"a.py": "x = 1"}}
        await s.commit()
    async with Session() as s:
        task = await s.get(Task, "t-empty")
        # 意图不存在 → _persist_planned 拿不到项目，直接返回
        assert (await ee._finalize_project(s, task, "completed"))["project"] is None


@pytest.mark.asyncio
async def test_finalize_partial_and_exception(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-part", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-part", user_input="x", project_id="p-part",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-part", intent_id="i-part", status="failed", runtime_profile="flash"))
        s.add(SubTask(id="s-part", task_id="t-part", node_id="n1", status="completed",
                      output_data={"files": {"a.py": "x = 1"}}))
        await s.commit()
    async with Session() as s:
        task = await s.get(Task, "t-part")
        result = await ee._finalize_project(s, task, "failed")
        project = await s.get(Project, "p-part")
    assert result["status"] == "partial"
    assert project.verify["skipped"]

    async def boom(db, task, planned, phase="node"):
        raise RuntimeError("persist down")

    monkeypatch.setattr(ee, "_persist_planned", boom)
    async with Session() as s:
        task = await s.get(Task, "t-part")
        assert (await ee._finalize_project(s, task, "failed"))["status"] == ""


@pytest.mark.asyncio
async def test_finalize_legacy_broken_uses_planned_nodes(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-lb", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-lb", user_input="x", project_id="p-lb",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-lb", intent_id="i-lb", status="completed", runtime_profile="flash",
                   dag_definition={"project": {"language": "python"}}))
        s.add(SubTask(id="s-lb", task_id="t-lb", node_id="n1", status="completed",
                      description="n1", output_data={"files": {"a.py": "X = 1"}}))
        await s.commit()

    async def fake_verify(*args, **kwargs):
        return SandboxResult(ok=False, language="python", verified=True,
                             broken_files=["a.py"])

    monkeypatch.setattr("app.core.sandbox.verify_project", fake_verify)
    async with Session() as s:
        task = await s.get(Task, "t-lb")
        result = await ee._finalize_project(s, task, "completed")
    assert result["status"] == "broken"
    assert result["broken_nodes"] == ["n1"]
    assert result["legacy_broken"] == []


@pytest.mark.asyncio
async def test_execute_subtask_isolated_missing_and_deps(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-iso2", status="running"))
        s.add(SubTask(id="dep", task_id="t-iso2", node_id="n0", status="completed"))
        s.add(SubTask(id="child", task_id="t-iso2", node_id="n1", status="pending",
                      dependencies=["n0"]))
        await s.commit()

    captured = []

    async def fake_execute(session, subtask, by_node, owner_id):
        captured.append((subtask.id, list(by_node)))

    monkeypatch.setattr(ee, "_execute_subtask", fake_execute)
    await ee._execute_subtask_isolated("t-iso2", "missing", "u1")
    await ee._execute_subtask_isolated("t-iso2", "child", "u1")
    assert captured == [("child", ["n0"])]


@pytest.mark.asyncio
async def test_execute_subtask_repair_hint(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        st.input_data = {**st.input_data, "_repair_hint": "上次编译失败"}
        await s.commit()
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "completed"


@pytest.mark.asyncio
async def test_execute_subtask_config_exception(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-cfg")
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)

    async def boom(*args, **kwargs):
        raise RuntimeError("cfg down")

    monkeypatch.setattr(ee, "resolve_agent_config_by_id", boom)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "completed"


@pytest.mark.asyncio
async def test_execute_subtask_race_path(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)
    async with Session() as s:
        s.add(Agent(id="ra1", name="A1", type="code_agent", endpoint="http://a1",
                    status="online", capabilities=[]))
        s.add(Agent(id="ra2", name="A2", type="code_agent", endpoint="http://a2",
                    status="online", capabilities=[]))
        await s.commit()
    events, _ = _patch_exec_deps(monkeypatch)

    from app.config import settings
    monkeypatch.setattr(settings, "agent_race_enabled", True)
    monkeypatch.setattr(settings, "agent_race_candidates", 2)
    from app.core.agent_race import RaceResult

    async def fake_race(agent_ids, dispatch, validate, min_agree=1, timeout=None):
        await validate("ra1", {"files": {"race.py": "print(1)"}})
        return RaceResult(
            output={"files": {"race.py": "print(1)"}}, winner_id="ra1",
            passed_count=2, conflict=True,
            file_conflicts=[{
                "path": "race.py", "winner_agent_id": "ra1",
                "other_agent_id": "ra2", "resolution": "winner",
            }],
        )

    monkeypatch.setattr("app.core.agent_race.run_race", fake_race)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "completed"
        conflicts = (await s.execute(select(RaceConflict))).scalars().all()
        assert conflicts and conflicts[0].path == "race.py"


@pytest.mark.asyncio
async def test_execute_subtask_validation_warnings(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session)

    class WarnValidation:
        passed = True
        errors = []
        warnings = ["建议补充类型注解"]

    events, fake_healing = _patch_exec_deps(monkeypatch, validation=WarnValidation)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="u1")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.output_data["_validation_warnings"] == ["建议补充类型注解"]


@pytest.mark.asyncio
async def test_execute_task_cancel_inside_level(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_exec(sqlite_db)

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session,
        isolated=_isolated_setting(Session, status="completed", set_task_status="cancelled"),
    )
    assert await ee.execute_task("t-run") == {"status": "cancelled"}


def _two_node_dag():
    return {"nodes": [
        {"node_id": "n1", "agent_type": "code_agent", "description": "a", "dependencies": []},
        {"node_id": "n2", "agent_type": "code_agent", "description": "b", "dependencies": []},
    ], "edges": []}


async def _seed_two(sqlite_db):
    engine, Session = sqlite_db
    async with Session() as s:
        s.add(Task(id="t-run", status="pending", runtime_profile="flash",
                   dag_definition=_two_node_dag()))
        s.add(SubTask(id="s1", task_id="t-run", node_id="n1", status="pending",
                      description="a", dependencies=[]))
        s.add(SubTask(id="s2", task_id="t-run", node_id="n2", status="pending",
                      description="b", dependencies=[]))
        await s.commit()
    return Session


def _isolated_first(Session, first_status):
    async def fake(task_id, sid, owner_id=""):
        async with Session() as s:
            st = await s.get(SubTask, sid)
            if sid == "s1":
                st.status = first_status
            await s.commit()

    return fake


@pytest.mark.asyncio
async def test_execute_task_failed_blocks_other_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_two(sqlite_db)
    _patch_execute_task(monkeypatch, Session, isolated=_isolated_first(Session, "failed"))
    assert await ee.execute_task("t-run") == {"status": "failed"}
    async with Session() as s:
        assert (await s.get(SubTask, "s2")).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_task_cancelled_blocks_other_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_two(sqlite_db)
    _patch_execute_task(monkeypatch, Session, isolated=_isolated_first(Session, "cancelled"))
    assert await ee.execute_task("t-run") == {"status": "cancelled"}
    async with Session() as s:
        assert (await s.get(SubTask, "s2")).status == "cancelled"


@pytest.mark.asyncio
async def test_execute_task_final_cancel_marks_waiting(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_two(sqlite_db)
    calls = {"n": 0}

    async def cancel_at_end(task_id):
        calls["n"] += 1
        return calls["n"] >= 3

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(
        monkeypatch, Session,
        isolated=_isolated_first(Session, "completed"), cancel=cancel_at_end,
    )
    assert await ee.execute_task("t-run") == {"status": "cancelled"}
    async with Session() as s:
        assert (await s.get(SubTask, "s2")).status == "cancelled"


@pytest.mark.asyncio
async def test_fail_subtask_on_gate_timeout_exception(monkeypatch):
    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("db down")

    monkeypatch.setattr("app.db.async_session", BrokenFactory())
    await ee._fail_subtask_on_gate_timeout("x", "busy")


@pytest.mark.asyncio
async def test_cancel_agent_task_post_failure(monkeypatch):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError("network down")

    monkeypatch.setattr(ee.httpx, "AsyncClient", FakeClient)
    await ee._cancel_agent_task(SimpleNamespace(endpoint="http://a", auth_token_enc=""), "t1")


@pytest.mark.asyncio
async def test_stream_via_agent_ends_without_result(monkeypatch):
    async def fake_publish(*args, **kwargs):
        return 0

    monkeypatch.setattr("app.core.redis_client.publish_subtask_stream", fake_publish)
    _FakeStreamClient.response = _FakeStreamResp(lines=[
        "event: delta", 'data: {"text": "x"}', "",
    ])
    assert await ee.stream_via_agent(_FakeStreamClient(), "http://a", {}, {}) is None


@pytest.mark.asyncio
async def test_run_with_cancel_external_cancel(monkeypatch):
    async def hb(*args, **kwargs):
        return True

    monkeypatch.setattr(ee, "touch_task_heartbeat", hb)

    async def never():
        await asyncio.sleep(5)

    task = asyncio.create_task(ee._run_with_cancel(never(), "t1", poll_interval=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_persist_planned_invalid_read_and_write_errors(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-edge", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-edge", user_input="x", project_id="p-edge",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-edge", intent_id="i-edge", status="running", runtime_profile="flash"))
        await s.commit()

    project_dir = tmp_path / "projects" / "p-edge"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "requirements.txt").write_bytes(b"\xff\xfe\x00bad")
    (project_dir / "dir.py").mkdir()

    planned = {
        "../evil.py": _slot("x = 1"),
        "requirements.txt": _slot("fastapi==1"),
        "dir.py": _slot("z = 3"),
    }
    async with Session() as s:
        task = await s.get(Task, "t-edge")
        out = await ee._persist_planned(s, task, planned, phase="final")
        empty = await ee._persist_planned(s, task, {}, phase="final")
    written = {i["path"] for i in out["written"]}
    assert written == {"requirements.txt"}
    assert empty["written"] == []


@pytest.mark.asyncio
async def test_flush_subtask_task_missing_and_exception(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-fl2", status="running"))
        s.add(SubTask(id="no-task-sub", task_id="ghost-task", node_id="n1",
                      status="completed", output_data={"files": {"a.py": "x = 1"}}))
        s.add(SubTask(id="boom-sub", task_id="t-fl2", node_id="n1", status="completed",
                      input_data={"files": ["b.py"]},
                      output_data={"files": {"b.py": "y = 2"}}))
        await s.commit()

    async def boom(*args, **kwargs):
        raise RuntimeError("persist down")

    monkeypatch.setattr(ee, "_persist_planned", boom)
    await ee._flush_subtask_output("ghost-task", "no-task-sub")
    await ee._flush_subtask_output("t-fl2", "boom-sub")


@pytest.mark.asyncio
async def test_settle_aborted_marks_unfinished_nodes(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    monkeypatch.setattr("app.db.async_session", Session)
    async with Session() as s:
        s.add(Task(id="t-unf", status="running", runtime_profile="flash"))
        s.add(SubTask(id="u-done", task_id="t-unf", node_id="n1", status="completed"))
        s.add(SubTask(id="u-run", task_id="t-unf", node_id="n2", status="running"))
        await s.commit()

    async def fake_finalize(db, task, outcome):
        return {"status": "partial"}

    monkeypatch.setattr(ee, "_finalize_project", fake_finalize)
    result = await ee._settle_aborted_project("t-unf")
    assert result["status"] == "partial"
    async with Session() as s:
        row = await s.get(SubTask, "u-run")
        assert row.status == "failed"
        assert row.error_message


@pytest.mark.asyncio
async def test_finalize_ready_status(sqlite_db, tmp_path, monkeypatch):
    engine, Session = sqlite_db
    st = SubTask(id="s-ready", task_id="t-fin", node_id="n1", status="completed",
                 description="n1", output_data={"files": {"a.py": "X = 1"}})
    await _seed_finalize(Session, tmp_path, monkeypatch, [st], [])

    async def fake_verify(*args, **kwargs):
        return SandboxResult(ok=True, language="python", verified=True)

    monkeypatch.setattr("app.core.sandbox.verify_project", fake_verify)
    async with Session() as s:
        task = await s.get(Task, "t-fin")
        result = await ee._finalize_project(s, task, "completed")
    assert result["status"] == "ready"


@pytest.mark.asyncio
async def test_execute_subtask_release_busy_agent_failure(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    sid = await _prepare_subtask(Session, agent_id="ag-rel")
    events, fake_healing = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee, "self_healing_execute", fake_healing)
    calls = {"n": 0}

    async def cancel_second(task_id):
        calls["n"] += 1
        return calls["n"] >= 2

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ee, "check_cancellation", cancel_second)
    monkeypatch.setattr(ee, "set_agent_online", boom)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        assert (await s.get(SubTask, sid)).status == "cancelled"


def test_collect_planned_empty_code_skipped():
    st = SimpleNamespace(node_id="n1", id="s1", description="空", status="completed",
                         output_data={"code": ""})
    planned, _ = ee._collect_planned([st])
    assert planned == {}
    pending = SimpleNamespace(node_id="n2", id="s2", description="待办", status="pending",
                              output_data={"files": {"p.py": "x = 1"}})
    no_output = SimpleNamespace(node_id="n3", id="s3", description="无产物", status="completed",
                                output_data=None)
    planned, _ = ee._collect_planned([pending, no_output], statuses=("completed",))
    assert planned == {}


@pytest.mark.asyncio
async def test_execute_task_cancel_inside_level_marks_pending(sqlite_db, monkeypatch):
    engine, Session = sqlite_db
    await _seed_two(sqlite_db)

    async def fake(task_id, sid, owner_id=""):
        async with Session() as s:
            st = await s.get(SubTask, sid)
            if sid == "s1":
                st.status = "completed"
                task = await s.get(Task, task_id)
                task.status = "cancelled"
            await s.commit()

    from app.config import settings
    monkeypatch.setattr(settings, "sandbox_repair_enabled", False)
    _patch_execute_task(monkeypatch, Session, isolated=fake)
    assert await ee.execute_task("t-run") == {"status": "cancelled"}
    async with Session() as s:
        assert (await s.get(SubTask, "s2")).status == "cancelled"


@pytest.mark.parametrize("kind", ["invalid", "inform_str", "reject", "propose", "no_endpoint"])
@pytest.mark.asyncio
async def test_execute_subtask_dispatch_response_variants(sqlite_db, monkeypatch, kind):
    engine, Session = sqlite_db
    agent_id = f"ag-{kind}"
    sid = await _prepare_subtask(Session, agent_id=agent_id)
    events, _ = _patch_exec_deps(monkeypatch)
    monkeypatch.setattr(ee.httpx, "AsyncClient", _FakeAgentClient)

    from app.config import settings
    monkeypatch.setattr(settings, "agent_stream_enabled", False)
    monkeypatch.setattr(settings, "agent_task_token", "")

    if kind == "no_endpoint":
        async with Session() as s:
            agent = await s.get(Agent, agent_id)
            agent.endpoint = ""
            await s.commit()

    async def no_agents(db, owner_id=""):
        return []

    monkeypatch.setattr("app.services.agent_service.list_online_agents", no_agents)
    monkeypatch.setattr(ee, "resolve_model_config", lambda agent: None)
    cfg = SimpleNamespace(model="m1", provider="openai")

    async def first_cfg(db, owner_id=None):
        return cfg

    monkeypatch.setattr(ee, "resolve_first_agent_config", first_cfg)

    async def fake_chat(config, messages, temperature=0.3, **kwargs):
        return "```python\nprint(9)\n```"

    monkeypatch.setattr(ee, "chat_completion_with_config", fake_chat)

    common = dict(sender_id=agent_id, receiver_id="orchestrator-01", session_id="t-exec")
    if kind == "invalid":
        payload = {"msg_id": "broken"}
    elif kind == "inform_str":
        payload = create_envelope(performative=Performative.INFORM,
                                  content={"result": "print(9)"}, **common)
    elif kind == "reject":
        payload = create_envelope(performative=Performative.REJECT,
                                  content={"error": "拒绝执行"}, **common)
    elif kind == "propose":
        payload = create_envelope(performative=Performative.PROPOSE,
                                  content={"files": {"a.py": "print(5)"}}, **common)
    else:
        payload = create_envelope(performative=Performative.INFORM,
                                  content={"result": {"files": {"a.py": "print(7)"}}}, **common)
    _FakeAgentClient.response = _FakeAgentResp(payload)
    _FakeAgentClient.error = None

    await sh.get_circuit_breaker().reset(agent_id)
    async with Session() as s:
        st = await s.get(SubTask, sid)
        await ee._execute_subtask(s, st, {}, owner_id="")
    async with Session() as s:
        row = await s.get(SubTask, sid)
        assert row.status == "completed"
        assert row.output_data

