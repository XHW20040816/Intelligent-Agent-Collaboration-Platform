"""第十七轮：全局并发闸门 + messages 表清理 回归测试。"""
import asyncio
import contextlib
import inspect
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

sys.path.insert(0, ".")

from app.config import settings  # noqa: E402
from app.core import concurrency  # noqa: E402
from app.core.concurrency import (  # noqa: E402
    ConcurrencyWaitTimeout,
    LeaseGate,
    LocalGate,
)
from app.models.base import Base  # noqa: E402
from app.models.message import Message  # noqa: E402
from app.models.task import SubTask, Task  # noqa: E402
from app.services.maintenance import purge_messages, run_message_cleanup  # noqa: E402


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _reset_gate_singletons():
    """闸门是进程级单例：用例改了限流配置后必须重置，否则污染后续用例。"""
    yield
    concurrency.reset_gates()


@contextlib.asynccontextmanager
async def _db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'round17.db'}", poolclass=NullPool
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield session_factory
    finally:
        await engine.dispose()


def _message(session_id: str, ts: datetime, performative: str = "INFORM") -> Message:
    return Message(
        id=str(uuid.uuid4()),
        msg_id=str(uuid.uuid4()),
        session_id=session_id,
        sender_id="orchestrator",
        receiver_id="agent",
        performative=performative,
        content={},
        timestamp=ts,
    )


async def _redis_ready() -> bool:
    """确认 Redis 可用；顺便重建连接池。

    pytest 每个用例一个事件循环，而 redis 连接池是模块级单例：上一个用例的
    连接池绑定在已关闭的循环上，直接复用会抛 "Event loop is closed"。
    """
    import app.core.redis_client as rc

    with contextlib.suppress(Exception):
        await rc.close_redis()
    rc._pool = None
    rc._pubsub_pool = None
    try:
        client = await rc.get_redis()
        await client.ping()
        return True
    except Exception:
        return False


# ─── 1. 进程内闸门 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_local_gate_caps_concurrency():
    """上限 2 时，8 个并发任务的峰值并发必须 ≤ 2。"""
    gate = LocalGate("t", 2)
    running = 0
    peak = 0

    async def job():
        nonlocal running, peak
        async with _slot(gate):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1

    await asyncio.gather(*[job() for _ in range(8)])

    assert peak == 2
    assert gate.in_flight == 0
    assert gate.waiting == 0
    assert gate.admitted == 8
    assert gate.peak == 2


@contextlib.asynccontextmanager
async def _slot(gate: LocalGate):
    await gate.acquire(timeout=5)
    try:
        yield
    finally:
        gate.release()


@pytest.mark.asyncio
async def test_local_gate_releases_on_exception():
    """业务抛异常也要归还槽位，否则一次失败就永久少一个并发位。"""
    gate = LocalGate("t", 1)

    with pytest.raises(RuntimeError):
        async with _slot(gate):
            raise RuntimeError("boom")

    assert gate.in_flight == 0
    # 槽位确实回来了：再拿一次不阻塞
    await asyncio.wait_for(gate.acquire(timeout=1), timeout=2)
    gate.release()


@pytest.mark.asyncio
async def test_gate_wait_timeout_rejects():
    gate = LocalGate("t", 1)
    await gate.acquire()
    try:
        with pytest.raises(ConcurrencyWaitTimeout):
            await gate.acquire(timeout=0.2, tick=0.05)
        assert gate.rejected == 1
    finally:
        gate.release()


@pytest.mark.asyncio
async def test_gate_on_wait_callback_runs_while_queued():
    """排队期间要能回调（用于续任务心跳，否则看门狗会误杀排队中的任务）。"""
    gate = LocalGate("t", 1)
    await gate.acquire()
    calls = []

    async def keepalive():
        calls.append(1)

    with pytest.raises(ConcurrencyWaitTimeout):
        await gate.acquire(timeout=0.3, tick=0.05, on_wait=keepalive)
    gate.release()

    assert len(calls) >= 3


def test_module_gate_survives_multiple_event_loops():
    """信号量按事件循环隔离：两次 asyncio.run 不能抛 "bound to a different loop"。"""
    concurrency.reset_gates()

    async def hold():
        async with concurrency.task_slot():
            return 1

    assert asyncio.run(hold()) == 1
    assert asyncio.run(hold()) == 1
    assert concurrency.task_gate().in_flight == 0


@pytest.mark.asyncio
async def test_subtask_slot_releases_and_counts():
    concurrency.reset_gates()
    async with concurrency.subtask_slot(task_id="task-1"):
        assert concurrency.subtask_gate().in_flight == 1
    assert concurrency.subtask_gate().in_flight == 0


@pytest.mark.asyncio
async def test_evidence_slot_isolated_from_subtasks():
    """证据索引有自己的配额，不会和子任务执行抢槽位。"""
    concurrency.reset_gates()
    concurrency.subtask_gate().limit = 1
    async with concurrency.subtask_slot(task_id="t"):
        async with concurrency.evidence_slot():
            assert concurrency.evidence_gate().in_flight == 1
        assert concurrency.evidence_gate().in_flight == 0
    assert concurrency.subtask_gate().in_flight == 0


# ─── 2. 闸门接入点（结构守卫） ───────────────────────────────────────


def test_subtask_execution_takes_slot_before_session():
    """排队者不能持有数据库连接，所以槽位必须在 session 之前拿。"""
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._execute_subtask_isolated)
    assert "async with subtask_slot(" in src
    # 槽位包裹 session：subtask_slot 出现在 async_session() 之前
    assert src.index("subtask_slot(") < src.index("async_session()")
    assert "ConcurrencyWaitTimeout" in src
    # 排队期间续任务心跳（心跳 TTL 120s，排队久了会被看门狗误判孤儿）
    assert "touch_task_heartbeat" in src


def test_task_entry_uses_gate_and_keeps_heartbeat():
    from app.core import execution_runner

    src = inspect.getsource(execution_runner.run_execution_with_timeout)
    assert "task_gate()" in src
    assert "ConcurrencyWaitTimeout" in src
    # 排队中续心跳，避免看门狗把排队任务当孤儿回收
    assert "touch_task_heartbeat" in src
    assert src.index("gate.acquire") < src.index("wait_for")
    assert "gate.release()" in src


def test_evidence_index_uses_evidence_slot():
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._schedule_evidence_index)
    assert "evidence_slot()" in src


def test_health_exposes_concurrency_snapshot():
    from app.api import deps

    src = inspect.getsource(deps.check_system_health)
    assert "concurrency" in src


# ─── 3. 真实执行链路：闸门确实生效 ───────────────────────────────────


@pytest.mark.asyncio
async def test_execute_task_applies_subtask_gate(tmp_path, monkeypatch):
    """同层 6 个节点、上限 2：走真实 execute_task → _execute_subtask_isolated 链路，
    观测到的峰值并发必须 ≤ 2（只测闸门，节点本身用替身）。"""
    from app.core import execution_engine as ee

    monkeypatch.setattr(settings, "concurrency_max_subtasks", 2)
    concurrency.reset_gates()

    nodes = [{"node_id": f"n{i}", "agent_type": "code_agent",
              "description": f"节点{i}", "dependencies": []} for i in range(6)]

    async with _db(tmp_path) as Session:
        async with Session() as s:
            s.add(Task(id="gate-task", status="pending",
                       dag_definition={"nodes": nodes, "edges": []}))
            for i in range(6):
                s.add(SubTask(id=f"st-{i}", task_id="gate-task", node_id=f"n{i}",
                              description=f"节点{i}", status="pending",
                              dependencies=[], input_data={"agent_type": "code_agent"}))
            await s.commit()

        running = 0
        peak = 0
        done = []

        async def fake_subtask(db, subtask, all_subtasks, owner_id=""):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            done.append(subtask.id)

        async def ok(*args, **kwargs):
            return None

        async def fake_lock(*args, **kwargs):
            return "token"

        async def no_cancel(*args, **kwargs):
            return False

        monkeypatch.setattr("app.db.async_session", Session)
        monkeypatch.setattr(ee, "_execute_subtask", fake_subtask)
        monkeypatch.setattr(ee, "publish_task_status", ok)
        monkeypatch.setattr(ee, "publish_subtask_status", ok)
        monkeypatch.setattr(ee, "acquire_lock", fake_lock)
        monkeypatch.setattr(ee, "release_lock", ok)
        monkeypatch.setattr(ee, "check_cancellation", no_cancel)
        monkeypatch.setattr(ee, "clear_cancellation", ok)
        monkeypatch.setattr(ee, "touch_task_heartbeat", ok)
        monkeypatch.setattr(ee, "clear_task_heartbeat", ok)

        await ee.execute_task("gate-task")

    assert len(done) == 6
    assert peak == 2, f"闸门失效：峰值并发 {peak}"
    assert concurrency.subtask_gate().in_flight == 0


@pytest.mark.asyncio
async def test_execution_entry_holds_task_slot(monkeypatch):
    """API 入口要真正占住任务槽位，结束后归还。"""
    from app.core import execution_runner

    concurrency.reset_gates()
    gate = concurrency.task_gate()
    seen = {}

    async def fake_execute(task_id, preclaimed=False):
        seen["in_flight"] = gate.in_flight
        return {"status": "completed"}

    monkeypatch.setattr(execution_runner, "execute_task", fake_execute)

    await execution_runner.run_execution_with_timeout("t-1", preclaimed=True)

    assert seen["in_flight"] == 1
    assert gate.in_flight == 0


@pytest.mark.asyncio
async def test_execution_entry_fails_task_when_queue_timeout(monkeypatch):
    """排队超时要把任务明确置为 failed（"系统繁忙"），而不是让它一直挂着。"""
    from app.core import execution_runner

    monkeypatch.setattr(settings, "concurrency_max_tasks", 1)
    monkeypatch.setattr(settings, "concurrency_wait_timeout", 0)
    concurrency.reset_gates()
    gate = concurrency.task_gate()
    await gate.acquire()  # 占满唯一的任务槽位

    failed = []

    async def fake_fail(task_id, reason):
        failed.append((task_id, reason))

    async def should_not_run(*args, **kwargs):
        raise AssertionError("排队超时后不应再执行任务")

    monkeypatch.setattr(execution_runner, "_fail_task", fake_fail)
    monkeypatch.setattr(execution_runner, "execute_task", should_not_run)

    try:
        await execution_runner.run_execution_with_timeout("t-2", preclaimed=True)
    finally:
        gate.release()

    assert failed and failed[0][0] == "t-2"
    assert "系统繁忙" in failed[0][1]
    assert gate.in_flight == 0


# ─── 4. 排队超时 → 子任务明确失败 ────────────────────────────────────

@pytest.mark.asyncio
async def test_gate_timeout_marks_subtask_failed(tmp_path, monkeypatch):
    from app.core import execution_engine as ee

    async with _db(tmp_path) as Session:
        async with Session() as s:
            s.add(Task(id="task-1", status="running"))
            s.add(SubTask(id="st-1", task_id="task-1", node_id="node-1",
                          description="d", status="waiting"))
            await s.commit()

        monkeypatch.setattr("app.db.async_session", Session)

        published = []

        async def fake_publish(task_id, subtask_id, status):
            published.append((task_id, subtask_id, status))

        monkeypatch.setattr(ee, "publish_subtask_status", fake_publish)

        await ee._fail_subtask_on_gate_timeout("st-1", "队列已满 900s")

        async with Session() as s:
            row = (await s.execute(select(SubTask).where(SubTask.id == "st-1"))).scalar_one()
            assert row.status == "failed"
            assert "系统繁忙" in (row.error_message or "")
            assert row.completed_at is not None
        assert published == [("task-1", "st-1", "failed")]


@pytest.mark.asyncio
async def test_gate_timeout_does_not_override_cancelled(tmp_path, monkeypatch):
    """取消优先：已经 cancelled 的子任务不能被排队超时改写成 failed。"""
    from app.core import execution_engine as ee

    async with _db(tmp_path) as Session:
        async with Session() as s:
            s.add(Task(id="task-2", status="cancelled"))
            s.add(SubTask(id="st-2", task_id="task-2", node_id="node-2",
                          description="d", status="cancelled"))
            await s.commit()

        monkeypatch.setattr("app.db.async_session", Session)

        async def fake_publish(*args, **kwargs):
            pass

        monkeypatch.setattr(ee, "publish_subtask_status", fake_publish)

        await ee._fail_subtask_on_gate_timeout("st-2", "队列已满")

        async with Session() as s:
            row = (await s.execute(select(SubTask).where(SubTask.id == "st-2"))).scalar_one()
            assert row.status == "cancelled"


# ─── 4. 跨进程闸门（需要 Redis） ─────────────────────────────────────


@pytest.mark.asyncio
async def test_lease_gate_global_cap(monkeypatch):
    if not await _redis_ready():
        pytest.fail(
            "需要 Redis：跨进程闸门只在真实 KV 上成立，静默跳过等于并发上限从未被验证；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )

    from app.core.redis_client import get_redis

    monkeypatch.setattr(settings, "concurrency_wait_timeout", 1)
    gate = LeaseGate("test-cap", 2, lease_seconds=5, poll_interval=0.05)
    r = await get_redis()
    await r.delete(gate.key)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with gate.hold("h"):
            entered.set()
            await release.wait()

    tasks = [asyncio.create_task(holder()) for _ in range(2)]
    await asyncio.wait_for(entered.wait(), timeout=5)
    # 不能假设"0.2 秒内两个持有者都就位"：Windows 上 redis://localhost 首次建连
    # 要经过 IPv6→IPv4 回退，单次可达 2s（127.0.0.1 只要 16ms）。这里等的是
    # 最终配额被数对，而不是某个固定的快慢。
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and await r.zcard(gate.key) != 2:
        await asyncio.sleep(0.05)
    assert await r.zcard(gate.key) == 2

    with pytest.raises(ConcurrencyWaitTimeout):
        async with gate.hold("overflow"):
            pass

    release.set()
    await asyncio.gather(*tasks)
    assert await r.zcard(gate.key) == 0
    await r.delete(gate.key)


@pytest.mark.asyncio
async def test_lease_gate_reclaims_expired_lease():
    """持有者崩溃（不释放）时，租约过期自动回收配额，不会永久泄漏。"""
    if not await _redis_ready():
        pytest.fail(
            "需要 Redis：跨进程闸门只在真实 KV 上成立，静默跳过等于并发上限从未被验证；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )

    import time as _time

    from app.core.redis_client import get_redis

    gate = LeaseGate("test-expire", 1, lease_seconds=5, poll_interval=0.05)
    r = await get_redis()
    await r.delete(gate.key)

    # 模拟一个已经死掉的持有者：到期时间在过去
    await r.zadd(gate.key, {"dead:worker": int(_time.time() * 1000) - 5000})

    token = await gate._acquire("alive")
    assert token is not None
    try:
        assert await r.zcard(gate.key) == 1  # 只留下自己
    finally:
        await gate._release(token)
        await r.delete(gate.key)


# ─── 5. messages 清理 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purge_by_age(tmp_path):
    async with _db(tmp_path) as Session:
        async with Session() as s:
            for _ in range(30):
                s.add(_message("old", _now() - timedelta(days=100)))
            for _ in range(5):
                s.add(_message("fresh", _now() - timedelta(hours=1)))
            await s.commit()

        # 分批（每批 7 条）也要清干净
        stats = await purge_messages(session_factory=Session, retention_days=30,
                                     max_per_session=0, batch_size=7)

        async with Session() as s:
            left = (await s.execute(select(Message.session_id, func.count())
                                    .group_by(Message.session_id))).all()
        assert stats["deleted_by_age"] == 30
        assert dict(left) == {"fresh": 5}


@pytest.mark.asyncio
async def test_purge_by_session_cap_keeps_newest(tmp_path):
    """单会话超上限时保留最新 N 条（旧记录按时间升序被删）。"""
    async with _db(tmp_path) as Session:
        base = _now()
        async with Session() as s:
            for i in range(20):
                s.add(_message("hot", base - timedelta(minutes=i)))
            await s.commit()

        stats = await purge_messages(session_factory=Session, retention_days=0,
                                     max_per_session=5, batch_size=100)

        async with Session() as s:
            rows = (await s.execute(
                select(Message.timestamp).where(Message.session_id == "hot")
            )).scalars().all()
        assert stats["deleted_by_cap"] == 15
        assert len(rows) == 5
        # 保留的必须是最新的 5 条（时间戳都在最近 5 分钟内）
        assert min(rows) >= base - timedelta(minutes=5)


@pytest.mark.asyncio
async def test_purge_skips_running_task_sessions(tmp_path):
    """正在跑的会话不封顶，否则前端执行详情会突然清空。"""
    async with _db(tmp_path) as Session:
        base = _now()
        async with Session() as s:
            s.add(Task(id="live-task", status="running"))
            for i in range(20):
                s.add(_message("live-task", base - timedelta(minutes=i)))
            await s.commit()

        stats = await purge_messages(session_factory=Session, retention_days=0,
                                     max_per_session=5, batch_size=100)

        async with Session() as s:
            count = (await s.execute(
                select(func.count()).select_from(Message)
                .where(Message.session_id == "live-task")
            )).scalar()
        assert stats["deleted_by_cap"] == 0
        assert count == 20


@pytest.mark.asyncio
async def test_purge_disabled_keeps_everything(tmp_path):
    async with _db(tmp_path) as Session:
        async with Session() as s:
            for _ in range(10):
                s.add(_message("old", _now() - timedelta(days=999)))
            await s.commit()

        stats = await purge_messages(session_factory=Session, retention_days=0,
                                     max_per_session=0)
        # 返回里还会带 scanned / dry_run 等观测字段，这里只关心"一条没删"
        assert stats["deleted_by_age"] == 0
        assert stats["deleted_by_cap"] == 0
        assert stats["sessions_trimmed"] == 0

        async with Session() as s:
            count = (await s.execute(select(func.count()).select_from(Message))).scalar()
        assert count == 10


@pytest.mark.asyncio
async def test_run_message_cleanup_disabled(monkeypatch):
    monkeypatch.setattr(settings, "message_cleanup_enabled", False)
    assert await run_message_cleanup() == {}


@pytest.mark.asyncio
async def test_run_message_cleanup_skips_when_lock_held(monkeypatch):
    """多 worker 下抢不到锁就跳过，不能每个进程各清一遍。"""
    import app.core.redis_client as rc

    async def no_lock(*args, **kwargs):
        return None

    called = []

    async def fake_purge(*args, **kwargs):
        called.append(1)
        return {"deleted_by_age": 0, "deleted_by_cap": 0, "sessions_trimmed": 0}

    monkeypatch.setattr(settings, "message_cleanup_enabled", True)
    monkeypatch.setattr(rc, "acquire_lock", no_lock)
    monkeypatch.setattr("app.services.maintenance.purge_messages", fake_purge)

    assert await run_message_cleanup() == {}
    assert called == []


def test_lifespan_runs_cleanup_loop():
    from app import main

    src = inspect.getsource(main.lifespan)
    assert "_message_cleanup_loop" in src
    loop_src = inspect.getsource(main._message_cleanup_loop)
    assert "run_message_cleanup" in loop_src
    assert "asyncio.sleep" in loop_src
