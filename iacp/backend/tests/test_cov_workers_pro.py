"""行覆盖率补充：Workers、Pro 基础设施与 LLM 代理。

约定：
- 不访问真实 Kafka/Redis/Neo4j/Docker/LLM；全部用内存 fake 或 monkeypatch；
- 数据库使用临时 SQLite（不触碰 iacp_test）；Worker 通过 patch
  ``app.db.async_session`` 注入隔离会话；
- Worker 主循环用「消费函数置 stop / 抛异常」保证只跑有限轮次。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings

# ─── 通用工具 ────────────────────────────────────────────────────────


async def _session_factory(tmp_path, name: str = "cov.db"):
    import app.models  # noqa: F401 - 注册全部模型，保证 FK 可解析
    from app.models.base import Base

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _add_task(Session, **overrides) -> str:
    from app.models.task import Task

    values = {
        "owner_id": "u-1",
        "status": "pending",
        "runtime_profile": "pro",
        "engine_version": "pro-langgraph-v1",
        "execution_id": f"exec-{overrides.get('id', 'default')}",
        "state_version": 0,
    }
    values.update(overrides)
    values.pop("id", None)
    async with Session() as db:
        task = Task(**values)
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task.id


class _FakeRedis:
    """最小 Redis fake：只实现测试触及的方法，并记录调用。"""

    def __init__(self, *, set_result=True, xadd_raises=False, xack_raises=False):
        self.set_result = set_result
        self.xadd_raises = xadd_raises
        self.xack_raises = xack_raises
        self.sets: list[tuple] = []
        self.added: list[tuple] = []
        self.acked: list[tuple] = []

    async def set(self, *args, **kwargs):
        self.sets.append((args, kwargs))
        return self.set_result

    async def xadd(self, *args, **kwargs):
        if self.xadd_raises:
            raise RuntimeError("xadd down")
        self.added.append((args, kwargs))
        return "1-0"

    async def xack(self, *args, **kwargs):
        if self.xack_raises:
            raise RuntimeError("xack down")
        self.acked.append((args, kwargs))
        return 1


# ─── app/workers/pro_worker.py ──────────────────────────────────────


@pytest.mark.asyncio
async def test_pro_worker_task_id_helper():
    from app.workers import pro_worker

    assert pro_worker._task_id({"payload": {"task_id": "t1"}}) == "t1"
    assert pro_worker._task_id({"aggregate_id": "a1"}) == "a1"
    assert pro_worker._task_id({}) is None


@pytest.mark.asyncio
async def test_pro_worker_requested_rejections(tmp_path, monkeypatch):
    import app.db as app_db

    engine, Session = await _session_factory(tmp_path)
    monkeypatch.setattr(app_db, "async_session", Session)

    from app.workers import pro_worker

    called: list[str] = []

    async def fake_run(task_id, preclaimed=False):
        called.append(task_id)

    {"stop": asyncio.Event()}
    monkeypatch.setattr(pro_worker, "run_pro_execution", fake_run)
    monkeypatch.setattr(pro_worker, "signal_cancel", _noop_async)

    # 非 Pro / 缺 task_id / 任务不存在
    await pro_worker._handle_requested({"payload": {"runtime_profile": "flash", "task_id": "x"}})
    await pro_worker._handle_requested({"payload": {"runtime_profile": "pro"}})

    pro_id = await _add_task(Session, execution_id="exec-pro", state_version=0)
    flash_id = await _add_task(Session, runtime_profile="flash", execution_id="exec-flash")
    done_id = await _add_task(Session, status="completed", execution_id="exec-done")

    await pro_worker._handle_requested({"payload": {"task_id": "missing", "runtime_profile": "pro"}})
    # 数据库是 flash 档
    await pro_worker._handle_requested({"payload": {"task_id": flash_id, "runtime_profile": "pro"}})
    # owner 不一致
    await pro_worker._handle_requested(
        {"payload": {"task_id": pro_id, "runtime_profile": "pro", "owner_id": "other"}}
    )
    # execution 过期
    await pro_worker._handle_requested(
        {"payload": {"task_id": pro_id, "runtime_profile": "pro", "execution_id": "exec-old"}}
    )
    # state_version 过期
    await pro_worker._handle_requested(
        {"payload": {"task_id": pro_id, "runtime_profile": "pro", "state_version": -1}}
    )
    # 终态任务跳过
    await pro_worker._handle_requested({"payload": {"task_id": done_id, "runtime_profile": "pro"}})

    # 全部被拒，没有触发执行
    assert called == []

    # 正常推进：owner/execution/state 一致
    await pro_worker._handle_requested(
        {
            "payload": {
                "task_id": pro_id,
                "runtime_profile": "pro",
                "owner_id": "u-1",
                "execution_id": "exec-pro",
                "state_version": 0,
            }
        }
    )
    assert called == [pro_id]
    await engine.dispose()


async def _noop_async(*args, **kwargs):
    return None


@pytest.mark.asyncio
async def test_pro_worker_cancel_branches(tmp_path, monkeypatch):
    import app.db as app_db

    engine, Session = await _session_factory(tmp_path)
    monkeypatch.setattr(app_db, "async_session", Session)

    from app.models.task import SubTask, Task
    from app.workers import pro_worker

    cancelled: list[str] = []

    async def fake_signal(task_id, *args, **kwargs):
        cancelled.append(task_id)

    monkeypatch.setattr(pro_worker, "signal_cancel", fake_signal)

    pro_id = await _add_task(Session, status="running", execution_id="exec-c1")
    flash_id = await _add_task(Session, runtime_profile="flash", execution_id="exec-c2")
    done_id = await _add_task(Session, status="completed", execution_id="exec-c3")
    async with Session() as db:
        db.add(SubTask(task_id=pro_id, status="running", description="x"))
        await db.commit()

    await pro_worker._handle_cancel({"payload": {"runtime_profile": "flash", "task_id": pro_id}})
    await pro_worker._handle_cancel({"payload": {"runtime_profile": "pro"}})
    await pro_worker._handle_cancel({"payload": {"runtime_profile": "pro", "task_id": "missing"}})
    await pro_worker._handle_cancel({"payload": {"runtime_profile": "pro", "task_id": flash_id}})
    await pro_worker._handle_cancel(
        {"payload": {"runtime_profile": "pro", "task_id": pro_id, "owner_id": "other"}}
    )
    await pro_worker._handle_cancel({"payload": {"runtime_profile": "pro", "task_id": done_id}})
    assert cancelled == []

    await pro_worker._handle_cancel(
        {"payload": {"runtime_profile": "pro", "task_id": pro_id, "owner_id": "u-1"}}
    )
    assert cancelled == [pro_id]

    async with Session() as db:
        task = await db.get(Task, pro_id)
        assert task.status == "cancelled"
        subs = (
            await db.execute(select(SubTask).where(SubTask.task_id == pro_id))
        ).scalars().all()
        assert subs[0].status == "cancelled"
    await engine.dispose()


@pytest.mark.asyncio
async def test_pro_worker_main_normal_and_failure(monkeypatch):
    from app.workers import pro_worker

    async def normal_consume(topic, group, cid, handler, stop):
        await asyncio.sleep(0)
        stop.set()

    monkeypatch.setattr(pro_worker, "consume", normal_consume)
    await pro_worker._main(asyncio.Event())

    async def boom_consume(topic, group, cid, handler, stop):
        await asyncio.sleep(0)
        raise RuntimeError("consumer died")

    monkeypatch.setattr(pro_worker, "consume", boom_consume)
    with pytest.raises(RuntimeError):
        await pro_worker._main(asyncio.Event())

    async def cancelled_consume(topic, group, cid, handler, stop):
        stop.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(pro_worker, "consume", cancelled_consume)
    await pro_worker._main(asyncio.Event())


# ─── app/workers/flash_worker.py ────────────────────────────────────


@pytest.mark.asyncio
async def test_flash_worker_claim_from_db(tmp_path, monkeypatch):
    import app.db as app_db

    engine, Session = await _session_factory(tmp_path)
    monkeypatch.setattr(app_db, "async_session", Session)

    from app.workers import flash_worker

    task_id = await _add_task(Session, runtime_profile="flash", status="running")

    async def alive_false(_tid):
        return False

    monkeypatch.setattr(flash_worker, "task_heartbeat_alive", alive_false)
    assert await flash_worker._claim_from_db() == task_id

    async def alive_none(_tid):
        return None

    monkeypatch.setattr(flash_worker, "task_heartbeat_alive", alive_none)
    assert await flash_worker._claim_from_db() is None

    async def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(app_db, "async_session", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert await flash_worker._claim_from_db() is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_flash_worker_main_loop(monkeypatch):
    from app.workers import flash_worker

    monkeypatch.setattr(settings, "flash_worker_poll_seconds", 0.001)

    async def pop_none(timeout=2.0):
        stop_holder["event"].set()
        return None

    async def claim_none():
        return None

    stop_holder = {"event": asyncio.Event()}
    monkeypatch.setattr(flash_worker, "pop_flash_task", pop_none)
    monkeypatch.setattr(flash_worker, "_claim_from_db", claim_none)
    await flash_worker._main(stop_holder["event"])

    # 队列空但 DB 兜底拿到任务；执行异常被记录
    stop2 = asyncio.Event()
    calls = {"n": 0}

    async def pop_none_again(timeout=2.0):
        return None

    async def claim_one():
        calls["n"] += 1
        return "task-1" if calls["n"] == 1 else None

    async def run_boom(task_id, preclaimed=False):
        stop2.set()
        raise RuntimeError("exec failed")

    monkeypatch.setattr(flash_worker, "pop_flash_task", pop_none_again)
    monkeypatch.setattr(flash_worker, "_claim_from_db", claim_one)
    monkeypatch.setattr(flash_worker, "run_execution_with_timeout", run_boom)
    await flash_worker._main(stop2)

    # CancelledError 必须继续抛出
    write_holder = asyncio.Event()

    async def pop_task(timeout=2.0):
        write_holder.set()
        return "task-2"

    async def run_cancelled(task_id, preclaimed=False):
        raise asyncio.CancelledError

    monkeypatch.setattr(flash_worker, "pop_flash_task", pop_task)
    monkeypatch.setattr(flash_worker, "run_execution_with_timeout", run_cancelled)
    with pytest.raises(asyncio.CancelledError):
        await flash_worker._main(write_holder)


# ─── app/workers/knowledge_worker.py ────────────────────────────────


@pytest.mark.asyncio
async def test_knowledge_worker_handle_branches(tmp_path, monkeypatch):
    import app.db as app_db
    from app.core import knowledge_base

    engine, Session = await _session_factory(tmp_path)
    monkeypatch.setattr(app_db, "async_session", Session)

    from app.workers import knowledge_worker

    task_id = await _add_task(Session, owner_id="u-1", execution_id="exec-k1")
    other_id = await _add_task(Session, owner_id="u-2", execution_id="exec-k2")

    ingested: list[dict] = []
    organized: list[str] = []

    async def fake_ingest(**kwargs):
        ingested.append(kwargs)

    async def fake_organize(db, owner_id=None, runtime_profile="pro"):
        organized.append(owner_id)

    monkeypatch.setattr(knowledge_worker, "ingest_evidence", fake_ingest)
    monkeypatch.setattr(knowledge_base, "organize_pending", fake_organize)

    # 无 task_id：直接入库
    await knowledge_worker._handle({"payload": {"description": "d", "output": {}}})
    assert len(ingested) == 1

    # 任务不存在 / owner 不一致 → 拒绝
    await knowledge_worker._handle(
        {"payload": {"task_id": "missing", "owner_id": "u-1"}}
    )
    await knowledge_worker._handle(
        {"payload": {"task_id": other_id, "owner_id": "u-1"}}
    )
    assert len(ingested) == 1

    # 正常 Pro 事件：入库 + 组织
    await knowledge_worker._handle(
        {
            "payload": {
                "task_id": task_id,
                "owner_id": "u-1",
                "runtime_profile": "pro",
                "description": "ok",
                "output": {"a": 1},
            }
        }
    )
    assert len(ingested) == 2
    assert organized == ["u-1"]

    # 超时
    async def timeout_ingest(**kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(knowledge_worker, "ingest_evidence", timeout_ingest)
    await knowledge_worker._handle({"payload": {"description": "t"}})

    # 一般异常
    async def boom_ingest(**kwargs):
        raise RuntimeError("ingest down")

    monkeypatch.setattr(knowledge_worker, "ingest_evidence", boom_ingest)
    await knowledge_worker._handle({"payload": {"description": "b"}})

    # 组织失败被隔离
    monkeypatch.setattr(knowledge_worker, "ingest_evidence", fake_ingest)

    async def boom_organize(*args, **kwargs):
        raise RuntimeError("organize down")

    monkeypatch.setattr(knowledge_base, "organize_pending", boom_organize)
    await knowledge_worker._handle(
        {
            "payload": {
                "task_id": task_id,
                "owner_id": "u-1",
                "runtime_profile": "pro",
                "description": "ok2",
            }
        }
    )
    # pro 但没有 owner：不触发 organize
    await knowledge_worker._handle({"payload": {"runtime_profile": "pro"}})
    await engine.dispose()


@pytest.mark.asyncio
async def test_knowledge_worker_main(monkeypatch):
    from app.workers import knowledge_worker

    async def fake_consume(topic, group, cid, handler, stop):
        stop.set()

    monkeypatch.setattr(knowledge_worker, "consume", fake_consume)
    await knowledge_worker._main(asyncio.Event())


# ─── app/workers/neo4j_worker.py ────────────────────────────────────


@pytest.mark.asyncio
async def test_neo4j_worker_handlers(monkeypatch):
    from app.core import redis_client
    from app.workers import neo4j_worker

    fake_redis = _FakeRedis()
    # 该模块内部按同步方式取客户端（get_redis().set），用同步 lambda 提供 fake
    monkeypatch.setattr(redis_client, "get_redis", lambda *a, **k: fake_redis)

    async def ok(_payload):
        return {"status": "ok"}

    monkeypatch.setattr(neo4j_worker, "sync_ontology_event", ok)
    await neo4j_worker._handle({"payload": {}})
    assert len(fake_redis.sets) == 1

    async def skipped(_payload):
        return {"status": "skipped"}

    monkeypatch.setattr(neo4j_worker, "sync_ontology_event", skipped)
    await neo4j_worker._handle({"payload": {}})
    assert len(fake_redis.sets) == 1

    async def failed(_payload):
        return {"status": "error"}

    monkeypatch.setattr(neo4j_worker, "sync_ontology_event", failed)
    await neo4j_worker._handle({"payload": {}})

    # 记录同步时间失败不影响主流程
    async def broken_get_redis():
        raise RuntimeError("redis down")

    monkeypatch.setattr(redis_client, "get_redis", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("redis down")))
    monkeypatch.setattr(neo4j_worker, "sync_ontology_event", ok)
    await neo4j_worker._handle({"payload": {}})

    captured: list[dict] = []

    async def task_ok(payload):
        captured.append(payload)
        return {"status": "ok"}

    monkeypatch.setattr(neo4j_worker, "sync_task_event", task_ok)
    await neo4j_worker._handle_task({"payload": {"runtime_profile": "flash", "task_id": "x"}})
    assert captured == []
    await neo4j_worker._handle_task({"payload": {"runtime_profile": "pro", "task_id": "x"}})
    assert captured == [{"runtime_profile": "pro", "task_id": "x"}]

    async def task_failed(_payload):
        return {"status": "error"}

    monkeypatch.setattr(neo4j_worker, "sync_task_event", task_failed)
    await neo4j_worker._handle_task({"payload": {"task_id": "x"}})


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


@pytest.mark.asyncio
async def test_neo4j_worker_main(monkeypatch):
    from app.workers import neo4j_worker

    # 关闭时直接等待 stop
    monkeypatch.setattr(settings, "neo4j_enabled", False)
    stop = asyncio.Event()
    stop.set()
    await neo4j_worker._main(stop)

    monkeypatch.setattr(settings, "neo4j_enabled", True)

    async def ok_consume(topic, group, cid, handler, stop):
        stop.set()

    monkeypatch.setattr(neo4j_worker, "consume", ok_consume)
    await neo4j_worker._main(asyncio.Event())

    async def boom_consume(topic, group, cid, handler, stop):
        await asyncio.sleep(0)
        raise RuntimeError("sub died")

    monkeypatch.setattr(neo4j_worker, "consume", boom_consume)
    with pytest.raises(RuntimeError):
        await neo4j_worker._main(asyncio.Event())

    async def cancelled_consume(topic, group, cid, handler, stop):
        stop.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(neo4j_worker, "consume", cancelled_consume)
    await neo4j_worker._main(asyncio.Event())


# ─── app/workers/notification_worker.py ─────────────────────────────


@pytest.mark.asyncio
async def test_notification_worker_seen(tmp_path, monkeypatch):
    from app.workers import notification_worker

    assert await notification_worker._already_seen("") is False

    fake = _FakeRedis(set_result=True)
    monkeypatch.setattr(notification_worker, "get_redis", _async_return(fake))
    assert await notification_worker._already_seen("evt-1") is False

    fake2 = _FakeRedis(set_result=False)
    monkeypatch.setattr(notification_worker, "get_redis", _async_return(fake2))
    assert await notification_worker._already_seen("evt-2") is True

    async def broken():
        raise RuntimeError("redis down")

    monkeypatch.setattr(notification_worker, "get_redis", broken)
    assert await notification_worker._already_seen("evt-3") is False


@pytest.mark.asyncio
async def test_notification_worker_handle_branches(monkeypatch):
    from app.workers import notification_worker

    seen = {"value": False}

    async def fake_seen(_event_id):
        return seen["value"]

    monkeypatch.setattr(notification_worker, "_already_seen", fake_seen)
    task_events: list[tuple] = []
    sub_events: list[tuple] = []

    async def fake_task(task_id, status, extra=None):
        task_events.append((task_id, status, extra))

    async def fake_sub(task_id, subtask_id, status, extra=None):
        sub_events.append((task_id, subtask_id, status, extra))

    monkeypatch.setattr(notification_worker, "publish_task_status", fake_task)
    monkeypatch.setattr(notification_worker, "publish_subtask_status", fake_sub)

    seen["value"] = True
    await notification_worker._handle({"event_id": "e", "payload": {"runtime_profile": "pro"}})
    assert task_events == []

    seen["value"] = False
    # 非 Pro 丢弃
    await notification_worker._handle(
        {"event_id": "e2", "payload": {"runtime_profile": "flash", "task_id": "t"}}
    )
    assert task_events == []

    # 子任务事件
    await notification_worker._handle(
        {
            "event_id": "e3",
            "payload": {
                "runtime_profile": "pro",
                "task_id": "t",
                "subtask_id": "s",
                "status": "running",
                "state_version": "2",
            },
        }
    )
    assert sub_events and sub_events[0][0:3] == ("t", "s", "running")
    assert sub_events[0][3]["state_version"] == 2

    # 任务事件：task_id 回退 aggregate_id，status 回退 unknown
    await notification_worker._handle(
        {"event_id": "e4", "aggregate_id": "agg", "payload": {"runtime_profile": "pro"}}
    )
    assert task_events[-1][0:2] == ("agg", "unknown")


@pytest.mark.asyncio
async def test_notification_worker_main(monkeypatch):
    from app.workers import notification_worker

    async def fake_consume(topic, group, cid, handler, stop):
        stop.set()

    monkeypatch.setattr(notification_worker, "consume", fake_consume)
    await notification_worker._main(asyncio.Event())


# ─── app/workers/relay_worker.py ────────────────────────────────────


@pytest.mark.asyncio
async def test_relay_worker_main(monkeypatch):
    from app.workers import relay_worker

    closed: list[bool] = []

    async def fake_loop(stop):
        return None

    async def fake_close():
        closed.append(True)

    monkeypatch.setattr(relay_worker, "relay_loop", fake_loop)
    monkeypatch.setattr(relay_worker, "close_bus", fake_close)
    await relay_worker._main(asyncio.Event())
    assert closed == [True]

    async def boom_loop(stop):
        raise RuntimeError("relay down")

    monkeypatch.setattr(relay_worker, "relay_loop", boom_loop)
    with pytest.raises(RuntimeError):
        await relay_worker._main(asyncio.Event())
    assert closed == [True, True]


# ─── app/workers/common.py ──────────────────────────────────────────


def test_heartbeat_path_env(monkeypatch, tmp_path):
    from app.workers import common

    monkeypatch.setenv("WORKER_HEALTH_FILE", str(tmp_path / "h.health"))
    assert common.heartbeat_path() == tmp_path / "h.health"


def test_touch_heartbeat_writes(tmp_path, monkeypatch):
    from app.workers import common

    target = tmp_path / "sub" / "h.health"
    monkeypatch.setattr(common, "heartbeat_path", lambda: target)
    common.touch_heartbeat()
    content = target.read_text(encoding="utf-8")
    assert "consumers=" in content


@pytest.mark.asyncio
async def test_heartbeat_loop_one_round(monkeypatch):
    from app.workers import common

    stop = asyncio.Event()

    def touch():
        stop.set()

    monkeypatch.setattr(common, "touch_heartbeat", touch)
    await common._heartbeat_loop(stop)


@pytest.mark.asyncio
async def test_install_stop_handlers_fallback(monkeypatch):
    from app.workers import common

    class _Loop:
        def add_signal_handler(self, *args):
            raise RuntimeError("not supported")

    def bad_signal(*args):
        raise ValueError("no signal")

    monkeypatch.setattr(
        common, "asyncio", SimpleNamespace(get_running_loop=lambda: _Loop())
    )
    monkeypatch.setattr(
        common, "signal", SimpleNamespace(signal=bad_signal, SIGINT=2, SIGTERM=15)
    )
    common.install_stop_handlers(asyncio.Event())

    # 信号注册成功分支
    monkeypatch.setattr(
        common,
        "signal",
        SimpleNamespace(signal=lambda *a: None, SIGINT=2, SIGTERM=15),
    )
    common.install_stop_handlers(asyncio.Event())


@pytest.mark.asyncio
async def test_heartbeat_loop_timeout_branch(monkeypatch):
    from app.workers import common

    monkeypatch.setattr(common, "touch_heartbeat", lambda: None)
    monkeypatch.setattr(common, "HEARTBEAT_INTERVAL_SECONDS", 0.001)
    stop = asyncio.Event()

    async def setter():
        await asyncio.sleep(0.01)
        stop.set()

    task = asyncio.create_task(setter())
    await common._heartbeat_loop(stop)
    await task


@pytest.mark.asyncio
async def test_flash_worker_poll_timeout_branch(monkeypatch):
    from app.workers import flash_worker

    monkeypatch.setattr(settings, "flash_worker_poll_seconds", 0.001)

    async def pop_none(timeout=2.0):
        return None

    async def claim_none():
        return None

    monkeypatch.setattr(flash_worker, "pop_flash_task", pop_none)
    monkeypatch.setattr(flash_worker, "_claim_from_db", claim_none)
    stop = asyncio.Event()

    async def setter():
        await asyncio.sleep(0.01)
        stop.set()

    task = asyncio.create_task(setter())
    await flash_worker._main(stop)
    await task


@pytest.mark.asyncio
async def test_run_worker_normal_and_errors(monkeypatch):
    from app.workers import common

    monkeypatch.setattr(common, "install_stop_handlers", lambda stop: None)

    async def normal_body(stop):
        return None

    await common.run_worker("t", normal_body)

    async def raising_body(stop):
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await common.run_worker("t", raising_body)

    async def cancelled_body(stop):
        raise asyncio.CancelledError

    await common.run_worker("t", cancelled_body)

    # 心跳协程异常：退出时被吞掉，不影响主流程
    async def bad_heartbeat(stop):
        raise RuntimeError("heartbeat down")

    monkeypatch.setattr(common, "_heartbeat_loop", bad_heartbeat)
    await common.run_worker("t", normal_body)


# ─── app/pro/idempotency.py ─────────────────────────────────────────


def test_idempotency_keys_and_hash():
    from app.pro import idempotency

    assert idempotency.build_key("e", "n", 2) == "e:n:2"
    assert idempotency.request_hash({"b": 1, "a": 2}) == idempotency.request_hash(
        {"a": 2, "b": 1}
    )


@pytest.mark.asyncio
async def test_idempotency_begin_complete_fail(tmp_path):
    from app.models.pro import IdempotencyRecord
    from app.pro import idempotency

    engine, Session = await _session_factory(tmp_path)
    async with Session() as db:
        row, first = await idempotency.begin(db, "k-1", req_hash="h", owner_id="u")
        assert first is True
        assert row.status == "processing"
        row2, again = await idempotency.begin(db, "k-1")
        assert again is False and row2.idempotency_key == "k-1"

        await idempotency.complete(db, "k-1", {"ok": True})
        rec = (
            await db.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "k-1"
                )
            )
        ).scalar_one()
        assert rec.status == "completed" and rec.result_ref == {"ok": True}

        await idempotency.fail(db, "k-1", "bad")
        await db.refresh(rec)
        assert rec.status == "failed" and rec.result_ref == {"error": "bad"}

        # 记录不存在时静默返回
        await idempotency.complete(db, "missing")
        await idempotency.fail(db, "missing")
    await engine.dispose()


@pytest.mark.asyncio
async def test_idempotency_commit_false_and_conflict(tmp_path, monkeypatch):
    from app.models.pro import IdempotencyRecord
    from app.pro import idempotency

    engine, Session = await _session_factory(tmp_path)
    async with Session() as db:
        await idempotency.begin(db, "k-no-commit")
        await idempotency.complete(db, "k-no-commit", commit=False)
        rec = (
            await db.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "k-no-commit"
                )
            )
        ).scalar_one()
        assert rec.status == "completed"
        await idempotency.fail(db, "k-no-commit", "e", commit=False)
        assert rec.status == "failed"
    await engine.dispose()

    # 并发插入冲突：回滚后重读既有记录
    existing = SimpleNamespace(idempotency_key="k-conflict")
    calls = {"n": 0}

    async def fake_get(db, key):
        calls["n"] += 1
        return None if calls["n"] == 1 else existing

    monkeypatch.setattr(idempotency, "get_record", fake_get)

    class _FakeDB:
        def add(self, row):
            self.row = row

        async def commit(self):
            raise IntegrityError("stmt", {}, Exception("dup"))

        async def rollback(self):
            return None

    row, first = await idempotency.begin(_FakeDB(), "k-conflict")
    assert first is False and row is existing


# ─── app/pro/outbox.py ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outbox_enqueue_and_relay(tmp_path, monkeypatch):
    from app.models.pro import OutboxEvent
    from app.pro import outbox

    engine, Session = await _session_factory(tmp_path)

    async def fake_publish(topic, key, envelope):
        return None

    monkeypatch.setattr(outbox, "publish", fake_publish)

    async with Session() as db:
        assert await outbox.relay_once(db) == 0
        outbox.enqueue(
            db,
            event_id="evt-ok",
            event_type="task.status_changed",
            aggregate_id="t1",
            partition_key="t1",
            payload={"task_id": "t1", "runtime_profile": "pro", "state_version": 2},
        )
        outbox.enqueue(
            db,
            event_id="evt-unknown",
            event_type="weird.event",
            aggregate_id="t2",
            partition_key="t2",
            payload={},
        )
        await db.commit()
        published = await outbox.relay_once(db)
        assert published == 1
        rows = {
            r.event_id: r
            for r in (await db.execute(select(OutboxEvent))).scalars().all()
        }
        assert rows["evt-ok"].status == "published"
        assert rows["evt-unknown"].status == "failed"
        assert "unknown event_type" in rows["evt-unknown"].last_error
    await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_retry_and_max_retries(tmp_path, monkeypatch):
    from app.models.pro import OutboxEvent
    from app.pro import outbox
    from app.pro.bus import EventBusUnavailable

    engine, Session = await _session_factory(tmp_path)

    async def fail_publish(topic, key, envelope):
        raise EventBusUnavailable("bus down")

    monkeypatch.setattr(outbox, "publish", fail_publish)
    monkeypatch.setattr(settings, "outbox_max_retries", 3)

    async with Session() as db:
        outbox.enqueue(
            db,
            event_id="evt-retry",
            event_type="task.status_changed",
            aggregate_id="t",
            partition_key="t",
            payload={},
        )
        await db.commit()
        assert await outbox.relay_once(db) == 0
        row = (
            await db.execute(
                select(OutboxEvent).where(OutboxEvent.event_id == "evt-retry")
            )
        ).scalar_one()
        assert row.status == "pending" and row.retry_count == 1
        assert row.available_at is not None

        # 达到上限后转为 failed
        monkeypatch.setattr(settings, "outbox_max_retries", 1)
        row.retry_count = 0
        row.status = "pending"
        row.available_at = None
        await db.commit()
        assert await outbox.relay_once(db) == 0
        await db.refresh(row)
        assert row.status == "failed" and row.retry_count == 1
    await engine.dispose()


def test_outbox_envelope_created_at_none():
    from app.pro import outbox

    row = SimpleNamespace(
        event_id="e",
        event_type="t",
        event_version=1,
        aggregate_type="task",
        aggregate_id="a",
        partition_key="p",
        payload={"task_id": "tid", "not_top": 1},
        created_at=None,
    )
    envelope = outbox._envelope(row)
    assert envelope["task_id"] == "tid"
    assert "occurred_at" in envelope
    assert "not_top" not in envelope


@pytest.mark.asyncio
async def test_outbox_relay_loop(tmp_path, monkeypatch):
    import app.db as app_db
    from app.pro import outbox

    engine, Session = await _session_factory(tmp_path)
    monkeypatch.setattr(app_db, "async_session", Session)
    monkeypatch.setattr(settings, "outbox_relay_interval_seconds", 0.001)

    calls = {"n": 0}

    async def fake_relay_once(db, limit=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("relay down")
        stop_holder["event"].set()
        return 0

    stop_holder = {"event": asyncio.Event()}
    monkeypatch.setattr(outbox, "relay_once", fake_relay_once)
    await outbox.relay_loop(stop_holder["event"])
    assert calls["n"] == 2

    async def cancel_relay(db, limit=None):
        raise asyncio.CancelledError

    monkeypatch.setattr(outbox, "relay_once", cancel_relay)
    with pytest.raises(asyncio.CancelledError):
        await outbox.relay_loop(asyncio.Event())
    await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_relay_postgres_skip_locked(monkeypatch):
    """非 SQLite 方言会走 with_for_update(skip_locked=True) 分支。"""
    import uuid

    from sqlalchemy import delete

    from app.db import async_session
    from app.models.pro import OutboxEvent
    from app.pro import outbox

    event_id = f"cov-{uuid.uuid4().hex}"

    async def fake_publish(topic, key, envelope):
        return None

    monkeypatch.setattr(outbox, "publish", fake_publish)
    async with async_session() as db:
        outbox.enqueue(
            db,
            event_id=event_id,
            event_type="task.status_changed",
            aggregate_id="cov-task",
            partition_key="cov-task",
            payload={"task_id": "cov-task"},
        )
        await db.commit()
    try:
        async with async_session() as db:
            # 只需执行到 with_for_update 分支，不断言其它遗留行
            await outbox.relay_once(db, limit=10)
    finally:
        async with async_session() as db:
            await db.execute(delete(OutboxEvent).where(OutboxEvent.event_id == event_id))
            await db.commit()


# ─── app/pro/bus.py ─────────────────────────────────────────────────


def test_bus_signing(monkeypatch):
    from app.pro import bus

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: False)
    env = {"event_id": "e", "payload": {}}
    assert bus.sign_envelope(env) is env
    assert bus.verify_envelope(env) is True

    monkeypatch.setattr(settings, "event_signing_key", "secret")
    signed = bus.sign_envelope({"event_id": "e", "payload": {"a": 1}})
    assert signed["signature"]
    assert bus.verify_envelope(signed) is True
    tampered = dict(signed)
    tampered["payload"] = {"a": 2}
    assert bus.verify_envelope(tampered) is False
    assert bus.verify_envelope({"event_id": "none"}) is False

    # 生产环境回退 AGENT_TASK_TOKEN
    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: True)
    monkeypatch.setattr(settings, "agent_task_token", " prod-token ")
    assert bus._signing_key() == "prod-token"


def test_bus_mode_and_security(monkeypatch):
    from app.pro import bus

    # 依赖可导入时返回 True（先测真实分支，之后会被 monkeypatch 覆盖）
    monkeypatch.setitem(sys.modules, "aiokafka", types.ModuleType("aiokafka"))
    assert bus._kafka_importable() is True
    monkeypatch.setitem(sys.modules, "aiokafka", None)
    assert bus._kafka_importable() is False

    monkeypatch.setattr(bus, "_kafka_importable", lambda: True)
    monkeypatch.setattr(settings, "event_bus", "kafka")
    assert bus.bus_mode() == "kafka"
    monkeypatch.setattr(settings, "event_bus", "redis")
    assert bus.bus_mode() == "redis"
    monkeypatch.setattr(settings, "event_bus", "auto")
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "")
    assert bus.bus_mode() == "redis"
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "broker:9092")
    assert bus.bus_mode() == "kafka"
    # 选了 Kafka 但依赖缺失：直接报错，不再"缺依赖就换一种队列语义"
    monkeypatch.setattr(bus, "_kafka_importable", lambda: False)
    with pytest.raises(RuntimeError, match="aiokafka"):
        bus.bus_mode()
    monkeypatch.setattr(settings, "event_bus", "kafka")
    with pytest.raises(RuntimeError, match="EVENT_BUS=kafka"):
        bus.bus_mode()
    monkeypatch.setattr(settings, "event_bus", "raft")
    with pytest.raises(RuntimeError, match="EVENT_BUS"):
        bus.bus_mode()
    monkeypatch.setattr(settings, "event_bus", "auto")

    monkeypatch.setattr(settings, "kafka_security_protocol", "PLAINTEXT")
    assert bus._kafka_security_kwargs() == {}
    monkeypatch.setattr(settings, "kafka_security_protocol", "SASL_SSL")
    monkeypatch.setattr(settings, "kafka_sasl_mechanism", "plain")
    monkeypatch.setattr(settings, "kafka_sasl_username", "u")
    monkeypatch.setattr(settings, "kafka_sasl_password", "p")
    kwargs = bus._kafka_security_kwargs()
    assert kwargs["security_protocol"] == "SASL_SSL"
    assert kwargs["sasl_mechanism"] == "PLAIN"


def test_bus_make_envelope_and_default_consumer(monkeypatch):
    from app.pro import bus

    env = bus.make_envelope(
        event_type="t",
        aggregate_type="task",
        aggregate_id="a",
        partition_key="p",
        payload={"x": 1},
        event_id="fixed",
    )
    assert env["event_id"] == "fixed" and env["payload"] == {"x": 1}
    monkeypatch.setattr(settings, "worker_id", "wid")
    assert bus.default_consumer_id("k") == "wid"
    monkeypatch.setattr(settings, "worker_id", "")
    assert bus.default_consumer_id("k").startswith("k-")


@pytest.mark.asyncio
async def test_bus_publish_paths(monkeypatch):
    from app.pro import bus

    sent: list[tuple] = []

    class _Producer:
        async def send_and_wait(self, topic, value, key):
            sent.append((topic, value, key))

    async def fake_producer():
        return _Producer()

    monkeypatch.setattr(bus, "_get_kafka_producer", fake_producer)
    monkeypatch.setattr(settings, "event_bus", "kafka")
    await bus.publish("topic", "k1", {"event_id": "e"})
    assert sent and sent[0][0] == "topic"

    # 总线异常统一转成 EventBusUnavailable
    class _Bad:
        async def send_and_wait(self, *args, **kwargs):
            raise RuntimeError("down")

    async def bad_producer():
        return _Bad()

    monkeypatch.setattr(bus, "_get_kafka_producer", bad_producer)
    with pytest.raises(bus.EventBusUnavailable):
        await bus.publish("topic", "k", {"event_id": "e"})

    # EventBusUnavailable 原样抛出
    class _Unavailable:
        async def send_and_wait(self, *args, **kwargs):
            raise bus.EventBusUnavailable("no")

    async def unavailable_producer():
        return _Unavailable()

    monkeypatch.setattr(bus, "_get_kafka_producer", unavailable_producer)
    with pytest.raises(bus.EventBusUnavailable):
        await bus.publish("topic", "k", {})

    # Redis 分支
    monkeypatch.setattr(settings, "event_bus", "redis")
    fake = _FakeRedis()
    monkeypatch.setattr(bus, "get_redis", _async_return(fake))
    await bus.publish("topic", "k", {"event_id": "e"})
    assert fake.added

    fake_bad = _FakeRedis(xadd_raises=True)
    monkeypatch.setattr(bus, "get_redis", _async_return(fake_bad))
    with pytest.raises(bus.EventBusUnavailable):
        await bus.publish("topic", "k", {})


@pytest.mark.asyncio
async def test_bus_get_producer_and_close(monkeypatch):
    from app.pro import bus

    started: list[bool] = []

    class _Producer:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def start(self):
            started.append(True)

        async def stop(self):
            raise RuntimeError("stop failed")

    fake_module = types.ModuleType("aiokafka")
    fake_module.AIOKafkaProducer = _Producer
    monkeypatch.setitem(sys.modules, "aiokafka", fake_module)
    monkeypatch.setattr(bus, "_producer", None)

    producer = await bus._get_kafka_producer()
    assert producer is not None and started == [True]
    # 已存在时直接返回
    assert await bus._get_kafka_producer() is producer

    # stop 失败被吞掉，仍清理全局引用
    await bus.close_bus()
    assert bus._producer is None


@pytest.mark.asyncio
async def test_process_stream_message_paths(monkeypatch):
    from app.pro import bus

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: False)

    handled: list[dict] = []

    async def handler(envelope):
        handled.append(envelope)

    r = _FakeRedis()
    await bus._process_stream_message(
        r, "s", "g", "1-0", {"payload": json.dumps({"event_id": "e"})}, handler, "t"
    )
    assert handled and r.acked

    # 业务异常 → DLQ + ACK
    async def boom(_envelope):
        raise RuntimeError("handler down")

    r2 = _FakeRedis()
    await bus._process_stream_message(
        r2, "s", "g", "2-0", {"payload": b'{"event_id": "e"}'}, boom, "t"
    )
    assert r2.added and r2.acked

    # 签名校验失败 → DLQ + ACK
    monkeypatch.setattr(settings, "event_signing_key", "secret")
    r3 = _FakeRedis()
    await bus._process_stream_message(
        r3, "s", "g", "3-0", {"payload": json.dumps({"event_id": "e"})}, handler, "t"
    )
    assert r3.added and r3.acked and "invalid signature" in str(r3.added[0])

    # 取消不 ACK
    monkeypatch.setattr(settings, "event_signing_key", "")

    async def cancel(_envelope):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await bus._process_stream_message(
            _FakeRedis(), "s", "g", "4-0", {"payload": "{}"}, cancel, "t"
        )

    # DLQ 写入失败 + ACK 失败都被吞掉
    monkeypatch.setattr(settings, "event_signing_key", "")
    r4 = _FakeRedis(xadd_raises=True, xack_raises=True)
    await bus._process_stream_message(
        r4, "s", "g", "5-0", {"payload": "{}"}, boom, "t"
    )
    r5 = _FakeRedis(xack_raises=True)
    await bus._process_stream_message(r5, "s", "g", "6-0", {"payload": "{}"}, handler, "t")


class _StreamRedis(_FakeRedis):
    def __init__(self, claimed=("0-0", []), entries=None, claim_raises=0, read_raises=0):
        super().__init__()
        self.claimed = claimed
        self.entries = entries or []
        self.claim_raises = claim_raises
        self.read_raises = read_raises
        self.claim_calls = 0
        self.read_calls = 0

    async def xgroup_create(self, *args, **kwargs):
        raise RuntimeError("BUSYGROUP")

    async def xautoclaim(self, *args, **kwargs):
        self.claim_calls += 1
        if self.claim_calls <= self.claim_raises:
            raise RuntimeError("no xautoclaim")
        return self.claimed

    async def xreadgroup(self, **kwargs):
        self.read_calls += 1
        if self.read_calls <= self.read_raises:
            raise RuntimeError("read down")
        return self.entries


@pytest.mark.asyncio
async def test_redis_consume_paths(monkeypatch):
    from app.pro import bus

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: False)
    monkeypatch.setattr(settings, "pro_worker_poll_seconds", 0.001)

    stop = asyncio.Event()
    seen: list[dict] = []

    async def handler(envelope):
        seen.append(envelope)
        stop.set()

    envelope = json.dumps({"event_id": "e"})
    r = _StreamRedis(
        claimed=("0-0", [("1-0", {"payload": envelope}), ("2-0", None)]),
        entries=[("stream", [("3-0", {"payload": envelope})])],
    )
    monkeypatch.setattr(bus, "get_redis", _async_return(r))
    await bus._redis_consume("t", "g", "c", handler, stop)
    assert len(seen) == 2 and r.acked

    # XAUTOCLAIM 连续失败：降级跳过接管，但读取继续
    stop2 = asyncio.Event()
    calls = {"n": 0}

    async def stop_handler(_envelope):
        calls["n"] += 1
        stop2.set()

    r2 = _StreamRedis(claim_raises=99, entries=[])

    async def read_and_stop(**kwargs):
        r2.read_calls += 1
        if r2.read_calls >= 4:
            stop2.set()
        return []

    r2.xreadgroup = read_and_stop
    monkeypatch.setattr(bus, "get_redis", _async_return(r2))
    await bus._redis_consume("t", "g", "c", stop_handler, stop2)
    assert r2.claim_calls == 3
    assert r2.read_calls >= 4

    # XREADGROUP 失败：记录并 sleep 后继续
    stop3 = asyncio.Event()
    r3 = _StreamRedis(claim_raises=99, read_raises=1)

    async def read_fail_then_stop(**kwargs):
        r3.read_calls += 1
        if r3.read_calls == 1:
            raise RuntimeError("read down")
        stop3.set()
        return []

    r3.xreadgroup = read_fail_then_stop
    monkeypatch.setattr(bus, "get_redis", _async_return(r3))
    await bus._redis_consume("t", "g", "c", stop_handler, stop3)

    # 处理消息时取消：不吞
    stop4 = asyncio.Event()

    async def cancel_handler(_envelope):
        raise asyncio.CancelledError

    r4 = _StreamRedis(claimed=("0-0", [("1-0", {"payload": envelope})]))
    monkeypatch.setattr(bus, "get_redis", _async_return(r4))
    with pytest.raises(asyncio.CancelledError):
        await bus._redis_consume("t", "g", "c", cancel_handler, stop4)

    # XREADGROUP 中取消：不吞
    stop5 = asyncio.Event()
    r5 = _StreamRedis(claim_raises=99)

    async def read_cancel(**kwargs):
        raise asyncio.CancelledError

    r5.xreadgroup = read_cancel
    monkeypatch.setattr(bus, "get_redis", _async_return(r5))
    with pytest.raises(asyncio.CancelledError):
        await bus._redis_consume("t", "g", "c", cancel_handler, stop5)


@pytest.mark.asyncio
async def test_redis_consume_falls_back_to_xpending_claim(monkeypatch):
    """Redis 5.0 没有 XAUTOCLAIM：连续失败后必须改用 XPENDING+XCLAIM 接管。

    Windows 演示包自带 redis-server 5.0.14，而 XAUTOCLAIM 是 6.2 的命令。
    连续失败 3 次就永久放弃接管会让崩溃消费者遗留的 pending 消息
    再没人处理，只能人工干预。降级路径按空闲阈值接管，语义与 6.2 一致。
    """
    from app.core import consumer_health
    from app.pro import bus

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: False)
    monkeypatch.setattr(settings, "pro_worker_poll_seconds", 0.001)
    monkeypatch.setattr(settings, "pro_stream_claim_idle_ms", 1000)
    # _redis_consume 会往全局 consumer_health 打点，跑完复原，避免影响
    # 断言"全局健康快照"的用例（如 test_bus_reconnect）
    consumer_health.reset()

    envelope = json.dumps({"event_id": "e"})
    seen: list[dict] = []
    stop = asyncio.Event()

    class _LegacyRedis(_StreamRedis):
        def __init__(self):
            super().__init__(claim_raises=3, entries=[])
            self.pending_calls = 0
            self.claimed_ids: list[str] = []

        async def xpending_range(self, *args, **kwargs):
            self.pending_calls += 1
            if self.pending_calls == 1:
                return [
                    {
                        "message_id": "1-0",
                        "consumer": "dead",
                        "time_since_delivered": 5000,
                        "times_delivered": 2,
                    },
                    {
                        "message_id": "2-0",
                        "consumer": "dead",
                        "time_since_delivered": 10,
                        "times_delivered": 1,
                    },
                ]
            return []

        async def xclaim(self, *args, **kwargs):
            self.claimed_ids = list(kwargs["message_ids"])
            return [("1-0", {"payload": envelope})]

        async def xreadgroup(self, **kwargs):
            self.read_calls += 1
            # 第 1 次降级接管成功后继续轮询，第 2 次无超时消息（走 return []）
            if self.pending_calls >= 2:
                stop.set()
            return []

    async def handler(_envelope):
        seen.append(_envelope)

    r = _LegacyRedis()
    monkeypatch.setattr(bus, "get_redis", _async_return(r))
    await bus._redis_consume("t-legacy", "g", "c", handler, stop)

    assert r.claim_calls == 3  # XAUTOCLAIM 试满 3 次后判定不支持
    assert r.claimed_ids == ["1-0"]  # 只接管空闲超阈值的消息
    assert len(seen) == 1 and r.acked  # 接管后照常处理并 ACK

    # 降级路径自身失败（例如 XPENDING 也被禁用）：只告警一次，循环继续读新消息
    stop2 = asyncio.Event()

    class _BrokenLegacyRedis(_StreamRedis):
        def __init__(self):
            super().__init__(claim_raises=3, entries=[])
            self.pending_calls = 0

        async def xpending_range(self, *args, **kwargs):
            self.pending_calls += 1
            raise RuntimeError("xpending disabled")

        async def xreadgroup(self, **kwargs):
            self.read_calls += 1
            # 第 4 轮开始进降级分支：第 1 次接管成功，第 2 次返回空（无超时消息）
            if self.pending_calls >= 2:
                stop2.set()
            return []

    r2 = _BrokenLegacyRedis()
    monkeypatch.setattr(bus, "get_redis", _async_return(r2))
    await bus._redis_consume("t-legacy-broken", "g", "c", handler, stop2)
    assert r2.pending_calls >= 1 and r2.read_calls >= 4

    # 降级路径中取消：不吞 CancelledError
    stop3 = asyncio.Event()

    class _CancelLegacyRedis(_StreamRedis):
        def __init__(self):
            super().__init__(claim_raises=3, entries=[])

        async def xpending_range(self, *args, **kwargs):
            raise asyncio.CancelledError

    r3 = _CancelLegacyRedis()
    monkeypatch.setattr(bus, "get_redis", _async_return(r3))
    with pytest.raises(asyncio.CancelledError):
        await bus._redis_consume("t-legacy-cancel", "g", "c", handler, stop3)
    consumer_health.reset()


@pytest.mark.asyncio
async def test_assert_brokers_resolvable(monkeypatch):
    from app.pro import bus

    await bus._assert_brokers_resolvable(SimpleNamespace(), "t")

    class _Cluster:
        def brokers(self):
            raise RuntimeError("meta not ready")

    await bus._assert_brokers_resolvable(
        SimpleNamespace(_client=SimpleNamespace(cluster=_Cluster())), "t"
    )

    class _ClusterDict:
        def brokers(self):
            return {"1": SimpleNamespace(host=None)}

    await bus._assert_brokers_resolvable(
        SimpleNamespace(_client=SimpleNamespace(cluster=_ClusterDict())), "t"
    )

    class _ClusterScalar:
        def brokers(self):
            return "not-a-container"

    await bus._assert_brokers_resolvable(
        SimpleNamespace(_client=SimpleNamespace(cluster=_ClusterScalar())), "t"
    )

    class _ClusterSet:
        def brokers(self):
            return {SimpleNamespace(host="")}

    await bus._assert_brokers_resolvable(
        SimpleNamespace(_client=SimpleNamespace(cluster=_ClusterSet())), "t"
    )

    class _GoodLoop:
        async def getaddrinfo(self, host, port, type=None):
            return []

    monkeypatch.setattr(
        bus, "asyncio", SimpleNamespace(get_running_loop=lambda: _GoodLoop())
    )
    class _ClusterGood:
        def brokers(self):
            return [SimpleNamespace(host="localhost")]

    await bus._assert_brokers_resolvable(
        SimpleNamespace(_client=SimpleNamespace(cluster=_ClusterGood())), "t"
    )

    class _BadLoop:
        async def getaddrinfo(self, host, port, type=None):
            raise OSError("dns fail")

    monkeypatch.setattr(
        bus, "asyncio", SimpleNamespace(get_running_loop=lambda: _BadLoop())
    )
    with pytest.raises(bus.EventBusUnavailable):
        await bus._assert_brokers_resolvable(
            SimpleNamespace(_client=SimpleNamespace(cluster=_ClusterGood())), "t"
        )


@pytest.mark.asyncio
async def test_kafka_consume_paths(monkeypatch):
    from app.pro import bus

    monkeypatch.setattr(settings, "event_signing_key", "")
    monkeypatch.setattr(bus, "is_production", lambda: False)
    monkeypatch.setattr(settings, "pro_worker_poll_seconds", 0.001)

    class _Tp:
        topic = "t"
        partition = 0

    class _Msg:
        def __init__(self, offset=0, value=b"{}"):
            self.offset = offset
            self.value = value

    class _Consumer:
        def __init__(self, *args, **kwargs):
            self.committed: list[tuple] = []
            self.seeked: list[tuple] = []
            self.stopped = False
            self.getmany_calls = 0

        async def start(self):
            return None

        async def stop(self):
            self.stopped = True

        async def commit(self, mapping):
            self.committed.append(mapping)

        async def seek(self, tp, offset):
            self.seeked.append((tp, offset))

        async def getmany(self, timeout_ms=0):
            self.getmany_calls += 1
            return self._next()

        def _next(self):
            return {}

    consumer_holder: dict[str, _Consumer] = {}

    class _FactoryConsumer(_Consumer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            consumer_holder["c"] = self

    fake_module = types.ModuleType("aiokafka")
    fake_module.AIOKafkaConsumer = _FactoryConsumer
    monkeypatch.setitem(sys.modules, "aiokafka", fake_module)

    # 正常消息 → handler + commit
    handled: list[dict] = []
    stop = asyncio.Event()

    class _OkConsumer(_FactoryConsumer):
        def _next(self):
            if self.getmany_calls == 1:
                return {_Tp(): [_Msg(0, json.dumps({"event_id": "e"}).encode())]}
            stop.set()
            return {}

    fake_module.AIOKafkaConsumer = _OkConsumer

    async def handler(envelope):
        handled.append(envelope)
        stop.set()

    await bus._kafka_consume("t", "g", "c", handler, stop)
    assert handled
    assert consumer_holder["c"].committed
    assert consumer_holder["c"].stopped

    # 签名错误 → 不处理，直接 commit
    stop2 = asyncio.Event()
    handled2: list[dict] = []
    monkeypatch.setattr(settings, "event_signing_key", "secret")

    class _InvalidConsumer(_FactoryConsumer):
        def _next(self):
            if self.getmany_calls == 1:
                return {_Tp(): [_Msg(0, b'{"event_id": "e"}')]}
            stop2.set()
            return {}

    fake_module.AIOKafkaConsumer = _InvalidConsumer

    async def handler2(envelope):
        handled2.append(envelope)
        stop2.set()

    await bus._kafka_consume("t", "g", "c", handler2, stop2)
    assert handled2 == []
    assert consumer_holder["c"].committed

    # 兼容 handler 异常：退回 offset 重试；第 6 次放弃并 commit
    monkeypatch.setattr(settings, "event_signing_key", "")
    stop3 = asyncio.Event()
    attempts = {"n": 0}

    class _RetryConsumer(_FactoryConsumer):
        def _next(self):
            if self.getmany_calls <= 6:
                return {_Tp(): [_Msg(0, b'{"event_id": "e"}')]}
            stop3.set()
            return {}

    fake_module.AIOKafkaConsumer = _RetryConsumer

    async def boom(_envelope):
        attempts["n"] += 1
        raise RuntimeError("handler down")

    await bus._kafka_consume("t", "g", "c", boom, stop3)
    assert attempts["n"] == 6
    assert consumer_holder["c"].seeked
    assert consumer_holder["c"].committed

    # handler 取消 → 原样抛出
    stop4 = asyncio.Event()

    class _CancelConsumer(_FactoryConsumer):
        def _next(self):
            if self.getmany_calls == 1:
                return {_Tp(): [_Msg(0, b'{"event_id": "e"}')]}
            stop4.set()
            return {}

    fake_module.AIOKafkaConsumer = _CancelConsumer

    async def cancel_handler(_envelope):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await bus._kafka_consume("t", "g", "c", cancel_handler, stop4)


@pytest.mark.asyncio
async def test_consume_wrapper_paths(monkeypatch):
    from app.pro import bus

    monkeypatch.setattr(bus, "CONNECT_BACKOFF_INITIAL_SECONDS", 0.001)
    monkeypatch.setattr(bus, "CONNECT_BACKOFF_MAX_SECONDS", 0.001)
    monkeypatch.setattr(settings, "event_bus", "redis")

    stop = asyncio.Event()
    stop.set()
    await bus.consume("t", "g", "c", lambda e: None, stop)

    # 正常结束：消费函数置 stop 后返回
    stop2 = asyncio.Event()

    async def consume_ok(topic, group, consumer, handler, ev):
        ev.set()

    monkeypatch.setattr(bus, "_redis_consume", consume_ok)
    await bus.consume("t", "g", "c", lambda e: None, stop2)

    # 未置 stop 直接返回 → 视为断连，退避后重试；第二次置位退出
    stop3 = asyncio.Event()
    calls = {"n": 0}

    async def consume_once(topic, group, consumer, handler, ev):
        calls["n"] += 1
        if calls["n"] >= 2:
            ev.set()

    monkeypatch.setattr(bus, "_redis_consume", consume_once)
    await bus.consume("t", "g", "c", lambda e: None, stop3)
    assert calls["n"] >= 2

    # 任意异常 → 退避重连
    stop4 = asyncio.Event()
    calls4 = {"n": 0}

    async def consume_boom(topic, group, consumer, handler, ev):
        calls4["n"] += 1
        if calls4["n"] >= 2:
            ev.set()
            return
        raise RuntimeError("connect down")

    monkeypatch.setattr(bus, "_redis_consume", consume_boom)
    await bus.consume("t", "g", "c", lambda e: None, stop4)
    assert calls4["n"] == 2

    # 取消 → mark false 并抛出
    stop5 = asyncio.Event()

    async def consume_cancel(topic, group, consumer, handler, ev):
        raise asyncio.CancelledError

    monkeypatch.setattr(bus, "_redis_consume", consume_cancel)
    with pytest.raises(asyncio.CancelledError):
        await bus.consume("t", "g", "c", lambda e: None, stop5)

    # Kafka 分支
    stop6 = asyncio.Event()

    async def consume_kafka(topic, group, consumer, handler, ev):
        ev.set()

    monkeypatch.setattr(settings, "event_bus", "kafka")
    monkeypatch.setattr(bus, "_kafka_consume", consume_kafka)
    await bus.consume("t", "g", "c", lambda e: None, stop6)


# ─── app/pro/plan_audit.py ──────────────────────────────────────────


def test_plan_audit_extract_variants():
    from app.pro import plan_audit

    assert plan_audit.extract_project_spec("") is None
    # 非法 JSON 后跟合法块
    text = '```json\n{bad}\n```\n```json\n{"file_tree": ["a.py"]}\n```'
    assert plan_audit.extract_project_spec(text) == {"file_tree": ["a.py"]}
    # project_spec 字典直接返回
    assert plan_audit.extract_project_spec(
        '```json\n{"project_spec": {"file_tree": ["a.py"]}}\n```'
    ) == {"file_tree": ["a.py"]}
    # project_spec 非 dict 时继续
    assert plan_audit.extract_project_spec('```json\n{"project_spec": 1}\n```') is None
    # 非 dict 根
    assert plan_audit.extract_project_spec('```json\n[1, 2]\n```\n```json\n{"file_tree": []}\n```') == {"file_tree": []}


def test_plan_audit_issue_branches():
    from app.pro import plan_audit

    spec = {
        "file_tree": ["a.py", "orphan.py"],
        "entry_points": ["missing.py"],
        "subtasks": [
            "not-a-dict",
            {"files": ["x.py"], "acceptance": ["ok"]},  # 缺 id
            {"id": "t1", "files": [], "acceptance": [], "depends_on": ["t9"]},
            {"id": "t2", "files": ["b.py"], "acceptance": ["ok"], "depends_on": ["t1"]},
        ],
    }
    result = plan_audit.audit_project_plan(spec)
    codes = {i["code"] for i in result["issues"]}
    assert {
        "entry_point_not_in_tree",
        "invalid_subtask",
        "subtask_missing_id",
        "subtask_no_files",
        "subtask_missing_acceptance",
        "file_not_in_tree",
        "unowned_file",
        "unknown_dependency",
    } <= codes
    assert result["passed"] is False
    assert result["stats"]["subtasks"] == 4

    text = plan_audit.format_audit_issues(result)
    assert "阻断项" in text
    assert plan_audit.format_audit_issues({"issues": []}) == "项目级审计通过，无阻断项。"


def test_plan_audit_empty_and_duplicate_branches():
    from app.pro import plan_audit

    assert plan_audit.audit_project_plan(None)["stats"] == {}
    empty = plan_audit.audit_project_plan(
        {"file_tree": [], "entry_points": [], "subtasks": []}
    )
    codes = {i["code"] for i in empty["issues"]}
    assert {"empty_file_tree", "missing_entry_points", "missing_subtasks"} <= codes

    dup = plan_audit.audit_project_plan(
        {
            "file_tree": ["a.py"],
            "entry_points": ["a.py"],
            "subtasks": [
                {"id": "t1", "files": ["a.py"], "acceptance": ["ok"]},
                {"id": "t2", "files": ["a.py"], "acceptance": ["ok"]},
            ],
        }
    )
    assert "duplicate_file_owner" in {i["code"] for i in dup["issues"]}

    cyclic = plan_audit.audit_project_plan(
        {
            "file_tree": ["a.py"],
            "entry_points": [],
            "subtasks": [
                {"id": "t1", "files": ["a.py"], "acceptance": ["ok"], "depends_on": ["t2"]},
                {"id": "t2", "files": [], "acceptance": ["ok"], "depends_on": ["t1"]},
            ],
        }
    )
    assert "dependency_cycle" in {i["code"] for i in cyclic["issues"]}


def test_plan_audit_repair_entry_files_and_cycle():
    from app.pro import plan_audit

    spec = {
        "file_tree": ["a.py"],
        "entry_points": ["e.py"],
        "subtasks": [
            {"id": "t1", "files": [], "acceptance": ["ok"]},
            {"id": "t2", "files": ["outside.py"], "acceptance": ["ok"]},
            {
                "id": "t3",
                "files": ["a.py", "a.py"],
                "acceptance": ["ok"],
                "depends_on": ["t4"],
            },
            {"id": "t4", "files": ["a.py"], "acceptance": ["ok"], "depends_on": ["t3"]},
        ],
    }
    repaired = plan_audit.repair_project_plan(spec, {})
    assert "e.py" in repaired["file_tree"]
    assert "src/t1.py" in repaired["file_tree"]
    assert "outside.py" in repaired["file_tree"]
    assert plan_audit._find_cycle(repaired["subtasks"]) is None


def test_plan_audit_cycle_and_repair_edges():
    from app.pro import plan_audit

    assert plan_audit._find_cycle([]) is None
    cycle = [
        {"id": "a", "depends_on": ["b"]},
        {"id": "b", "depends_on": ["a"]},
    ]
    assert set(plan_audit._find_cycle(cycle)) == {"a", "b"}

    # 非 dict spec：修复器返回可审计结构但不是原对象
    repaired = plan_audit.repair_project_plan("bad", {"issues": []})
    assert repaired == {"file_tree": [], "entry_points": [], "subtasks": []}

    # 重复归属 + 孤儿文件 + 缺 acceptance
    spec = {
        "file_tree": ["a.py", "b.py", "orphan.py"],
        "entry_points": [],
        "subtasks": [
            {"id": "t1", "files": ["a.py"], "acceptance": []},
            {"id": "t2", "files": ["a.py", "b.py"], "acceptance": ["ok"]},
            "bad",
        ],
    }
    fixed = plan_audit.repair_project_plan(spec, {})
    assert "orphan.py" in {p for t in fixed["subtasks"] if isinstance(t, dict) for p in t["files"]}
    assert fixed["subtasks"][0]["acceptance"]

    # 成环依赖被删除
    cyclic = {
        "file_tree": ["a.py"],
        "entry_points": [],
        "subtasks": [
            "bad",
            {"id": "t1", "files": ["a.py"], "acceptance": ["ok"], "depends_on": ["t2"]},
            {"id": "t2", "files": ["a.py"], "acceptance": ["ok"], "depends_on": ["t1"]},
        ],
    }
    fixed_cycle = plan_audit.repair_project_plan(cyclic, {})
    assert plan_audit._find_cycle(
        [t for t in fixed_cycle["subtasks"] if isinstance(t, dict)]
    ) is None


# ─── app/pro/llm_adapter.py ────────────────────────────────────────


@pytest.mark.asyncio
async def test_llm_adapter_fallbacks(monkeypatch):
    from app.core import llm_client
    from app.pro import llm_adapter as la

    calls: list[float] = []

    async def fake_completion(config, messages, temperature=0.3, profile="flash"):
        calls.append(temperature)
        return "builtin-text"

    monkeypatch.setattr(llm_client, "chat_completion_with_config", fake_completion)
    monkeypatch.setattr(la, "langchain_available", lambda: False)

    openai_cfg = SimpleNamespace(api_format="openai_chat", model="m", api_key="k", base_url="")
    res = await la.pro_chat_completion(openai_cfg, [{"role": "user", "content": "x"}])
    assert res.text == "builtin-text" and res.backend == "builtin-openai-sdk"

    anthropic_cfg = SimpleNamespace(api_format="anthropic_messages", model="m")
    res2 = await la.pro_chat_completion(anthropic_cfg, [], temperature=0.1)
    assert res2.backend == "builtin-anthropic-sdk"

    # LangChain 抛异常 → 回落且保留原版标签
    monkeypatch.setattr(la, "langchain_available", lambda: True)

    async def boom(*args, **kwargs):
        raise RuntimeError("lc down")

    monkeypatch.setattr(la, "_chat_langchain_openai", boom)
    res3 = await la.pro_chat_completion(openai_cfg, [])
    assert res3.backend == "builtin-openai-sdk"

    # LangChain 成功路径
    async def fake_lc(*args, **kwargs):
        return la.ProModelCall(text="lc-text", backend="langchain-chatopenai")

    monkeypatch.setattr(la, "_chat_langchain_openai", fake_lc)
    res4 = await la.pro_chat_completion(openai_cfg, [])
    assert res4.backend == "langchain-chatopenai"


@pytest.mark.asyncio
async def test_llm_adapter_langchain_impl(monkeypatch):
    from app.pro import llm_adapter as la

    class _Chat:
        instances: list["_Chat"] = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            _Chat.instances.append(self)
            self.content = "lc-ok"

        async def ainvoke(self, messages):
            self.messages = messages
            return SimpleNamespace(content=self.content)

    monkeypatch.setattr(la, "_langchain_openai_cls", _Chat)
    config = SimpleNamespace(model="m", api_key="k", base_url=" http://x ")
    res = await la._chat_langchain_openai(
        config, [{"role": "system", "content": "s"}], 0.2
    )
    assert res.text == "lc-ok"
    assert _Chat.instances[-1].kwargs["base_url"] == "http://x"

    # 多块内容拼接
    async def run_with_content(content):
        monkeypatch.setattr(
            la,
            "_langchain_openai_cls",
            lambda **kwargs: SimpleNamespace(
                ainvoke=_ainvoke_return(content)
            ),
        )
        return await la._chat_langchain_openai(config, [], 0.2)

    with pytest.raises(RuntimeError):
        await run_with_content("")

    monkeypatch.setattr(la, "_langchain_openai_cls", None)
    with pytest.raises(RuntimeError):
        await la._chat_langchain_openai(config, [], 0.2)


def _ainvoke_return(content):
    async def _inner(messages):
        return SimpleNamespace(content=content)

    return _inner


def test_llm_adapter_import_success(monkeypatch):
    from app.pro import llm_adapter as la

    monkeypatch.setattr(settings, "pro_langchain_enabled", True)
    monkeypatch.setattr(la, "_langchain_checked", False)
    monkeypatch.setattr(la, "_langchain_openai_cls", None)
    monkeypatch.delitem(sys.modules, "langchain_openai", raising=False)
    assert la.langchain_available() is True


def test_llm_adapter_misc(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from app.pro import llm_adapter as la

    monkeypatch.setenv("LLM_MAX_TOKENS", "123")
    assert la._resolve_max_tokens() == 123
    assert isinstance(la._to_langchain_message({"role": "system"}), SystemMessage)
    assert isinstance(la._to_langchain_message({"role": "assistant"}), AIMessage)
    assert isinstance(la._to_langchain_message({"role": "user"}), HumanMessage)

    monkeypatch.setattr(settings, "pro_langchain_enabled", False)
    assert la.langchain_available() is False

    # 打开开关但导入失败 → 缓存为不可用
    monkeypatch.setattr(settings, "pro_langchain_enabled", True)
    monkeypatch.setattr(la, "_langchain_checked", False)
    monkeypatch.setattr(la, "_langchain_openai_cls", None)
    monkeypatch.setitem(sys.modules, "langchain_openai", None)
    assert la.langchain_available() is False
    assert la.langchain_available() is False


# ─── harness/planning.py（原 app/pro/experiments.py，已移出生产包） ───

_PLAN = (
    "阶段一：需求分析与数据模型设计，明确存储、索引与边界。\n"
    "阶段二：实现核心链路与失败处理，包含重试、降级与补偿。\n"
    "阶段三：补齐可观测性与上线演练，覆盖指标、告警与回滚。"
)

_DOC = (
    "# 任务文档\n## 概述\n本服务提供统一能力，返回 code/message/data 结构。\n"
    "## 认证\n使用 Bearer Token，未认证返回 401。\n"
    "## 接口\nPOST /users 创建；GET /users/{id} 查询；DELETE 删除。\n"
    "## 错误码\n400 参数错误；401 未认证；404 不存在；409 冲突。\n"
    "## 失败处理\n失败重试与去重策略。\n## 监控\n成功率与延迟指标。"
)


def _judge_json(accepted=True, dims=None):
    return json.dumps(
        {
            "accepted": accepted,
            "blockers": [] if accepted else ["缺少回滚"],
            "dimensions": dims
            or {
                "failure_handling": accepted,
                "observability": accepted,
                "data_consistency": True,
                "idempotency": True,
            },
        },
        ensure_ascii=False,
    )


def test_experiments_prompt_and_judge_helpers():
    from harness import planning as experiments

    assert experiments._prompt_text("short") == "short"
    long_text = "x" * 100
    cut = experiments._prompt_text(long_text, limit=10)
    assert "省略" in cut

    assert experiments.judge_plan_structure("")["passed"] is False
    assert experiments.judge_plan_structure(_PLAN)["passed"] is True
    doc = experiments.judge_document_structure(_DOC, ["概述", "接口"])
    assert doc["passed"] is True
    assert experiments.judge_document_structure("", None)["passed"] is False


@pytest.mark.asyncio
async def test_experiments_judge_acceptance_paths():
    from harness import planning as experiments

    async def model_json(messages):
        return _judge_json(True)

    verdict = await experiments.judge_plan_acceptance(
        "topic", _PLAN, model_json, ["failure_handling"]
    )
    assert verdict["accepted"] is True

    async def model_false(messages):
        return _judge_json(True, dims={"failure_handling": False})

    verdict2 = await experiments.judge_plan_acceptance(
        "topic", _PLAN, model_false, ["failure_handling"]
    )
    assert verdict2["accepted"] is False

    # 非 JSON 输出 → 文本判定
    async def model_text(messages):
        return "## 结论：APPROVED"

    verdict3 = await experiments.judge_plan_acceptance("topic", _PLAN, model_text)
    assert verdict3["accepted"] is True
    assert "dimensions" not in verdict3


@pytest.mark.asyncio
async def test_experiments_planning_arms(tmp_path, monkeypatch):
    from app.pro import extensions
    from harness import planning as experiments

    monkeypatch.setattr(extensions, "autogen_available", lambda: True)

    async def model(messages):
        content = str(messages[-1].get("content") or "")
        if "请给出结论" in content:
            return _judge_json(True)
        return _PLAN

    async def fake_direct(topic, context, model_config, budget_chars=12000):
        return {
            "plan": _PLAN,
            "backend": "autogen-direct",
            "model_calls": 2,
            "usage": {"prompt_tokens": 1},
        }

    async def fake_plan_with_review(topic, context, call_model, **kwargs):
        return {
            "plan": _PLAN,
            "rounds": 1,
            "accepted": True,
            "backend": "autogen-agentchat",
            "model_calls": 3,
            "usage": {"prompt_tokens": 2},
            "degraded": "",
            "transcript": [{"source": "planner", "content": "x"}],
        }

    monkeypatch.setattr(experiments, "baseline_autogen_direct", fake_direct)
    monkeypatch.setattr(extensions, "plan_with_review", fake_plan_with_review)

    task = {
        "task_id": "t1",
        "topic": "topic",
        "context": "ctx",
        "quality_dimensions": ["data_consistency"],
    }
    summary = await experiments.run_planning_experiment(
        model,
        tmp_path,
        tasks=[task],
        max_rounds=1,
        model_config=SimpleNamespace(),
        arms=["baseline", "baseline_rubric", "direct", "extension"],
    )
    assert set(summary["arms"]) == {"baseline", "baseline_rubric", "direct", "extension"}
    assert summary["arms"]["extension"]["first_pass_rate"] == 1.0
    assert summary["arms"]["direct"]["model_calls_total"] >= 2

    # 显式臂过滤掉非法名称
    empty = await experiments.run_planning_experiment(
        model, tmp_path, tasks=[task], arms=["bogus"]
    )
    assert empty["arms"] == {}

    # with_repair 会追加 extension_repair 臂
    repaired_arm = await experiments.run_planning_experiment(
        model,
        tmp_path,
        tasks=[task],
        max_rounds=1,
        model_config=SimpleNamespace(),
        with_repair=True,
    )
    assert "extension_repair" in repaired_arm["arms"]


@pytest.mark.asyncio
async def test_experiments_repair_and_failure(tmp_path, monkeypatch):
    from app.pro import extensions
    from harness import planning as experiments

    state = {"judge": 0}

    async def model(messages):
        content = str(messages[-1].get("content") or "")
        if "请给出结论" in content:
            state["judge"] += 1
            if state["judge"] == 1:
                return _judge_json(False, dims={"failure_handling": False})
            return _judge_json(True)
        return _PLAN

    async def fake_plan_with_review(topic, context, call_model, **kwargs):
        return {
            "plan": _PLAN,
            "rounds": 1,
            "accepted": False,
            "backend": "builtin-debate",
            "model_calls": 1,
            "usage": {},
            "degraded": "",
            "transcript": [],
        }

    monkeypatch.setattr(extensions, "plan_with_review", fake_plan_with_review)
    task = {"task_id": "t2", "topic": "topic", "context": "ctx"}

    summary = await experiments.run_planning_experiment(
        model,
        tmp_path,
        tasks=[task],
        max_rounds=1,
        arms=["extension_repair"],
    )
    assert summary["repair"]["repaired"] == 1
    assert summary["repair"]["recovered"] == 1

    # 模型异常 → 失败样例仍落盘，实验不崩
    async def boom(messages):
        raise RuntimeError("model 401")

    failed = await experiments.run_planning_experiment(
        boom, tmp_path, tasks=[task], arms=["baseline"]
    )
    assert failed["arms"]["baseline"]["failed"] == 1

    records = list(tmp_path.glob("*-baseline.json"))
    assert records
    record = json.loads(records[0].read_text(encoding="utf-8"))
    assert record["error"].startswith("RuntimeError")


@pytest.mark.asyncio
async def test_baseline_autogen_direct(monkeypatch):
    from app.pro import extensions
    from harness import planning as experiments

    fake_agents = types.ModuleType("autogen_agentchat.agents")

    class _Agent:
        def __init__(self, name, model_client=None, system_message=""):
            self.name = name

        async def run(self, task):
            return SimpleNamespace(
                messages=[
                    SimpleNamespace(content=" ", source="x"),
                    SimpleNamespace(content="方案文本", source="direct_assistant"),
                ]
            )

    fake_agents.AssistantAgent = _Agent
    monkeypatch.setitem(sys.modules, "autogen_agentchat.agents", fake_agents)

    class _Client:
        async def close(self):
            raise RuntimeError("close failed")

    monkeypatch.setattr(extensions, "_autogen_model_client", lambda cfg: _Client())

    result = await experiments.baseline_autogen_direct("t", "ctx", SimpleNamespace())
    assert result["backend"] == "autogen-direct"
    assert result["plan"] == "方案文本"
    assert result["model_calls"] == 1
    assert "usage" in result


@pytest.mark.asyncio
async def test_experiments_document_arms(tmp_path, monkeypatch):
    from app.pro import extensions
    from harness import planning as experiments

    async def model(messages):
        return _DOC

    async def fake_generate(description, context, call_model, model_config=None):
        if description == "bad":
            raise RuntimeError("crewai down")
        return {
            "files": {"docs/a.md": _DOC},
            "pipeline": "crewai",
            "stages": ["a", "b"],
            "stage_outputs": ["a", "b"],
            "model_calls": 2,
            "usage": {"prompt_tokens": 1},
            "degraded": "",
        }

    monkeypatch.setattr(extensions, "generate_document", fake_generate)
    tasks = [
        {"task_id": "d1", "description": "good", "context": "c", "required_sections": ["概述"]},
        {"task_id": "d2", "description": "bad", "context": "c"},
    ]
    summary = await experiments.run_document_experiment(model, tmp_path, tasks=tasks)
    assert summary["kind"] == "document"
    assert summary["arms"]["extension"]["passed"] >= 1
    assert summary["arms"]["extension"]["failed"] == 1
    assert summary["arms"]["baseline"]["model_calls_total"] >= 1


def test_experiments_build_summary_bad_records(tmp_path):
    from harness import planning as experiments

    run_id = "runx"
    (tmp_path / f"{run_id}-bad-extension.json").write_text("{not-json", encoding="utf-8")
    (tmp_path / f"{run_id}-ok-extension.json").write_text(
        json.dumps({"first_pass": True}), encoding="utf-8"
    )
    (tmp_path / f"{run_id}-bad-extension_repair.json").write_text("{bad", encoding="utf-8")
    (tmp_path / f"{run_id}-ok-extension_repair.json").write_text(
        json.dumps({"repaired": True, "accepted": True}), encoding="utf-8"
    )
    arms = {
        "extension": {"passed": 1, "failed": 0, "calls": 2, "duration": 0.2, "first_pass": 1},
        "extension_repair": {"passed": 1, "failed": 0, "calls": 3, "duration": 0.3},
    }
    summary = experiments._build_summary(
        run_id, "planning", "v1", [{"task_id": "t"}], arms, tmp_path, 2
    )
    assert summary["max_rounds"] == 2
    assert summary["arms"]["extension"]["first_pass_rate"] == 1.0
    assert summary["repair"]["repaired"] == 1
    assert summary["repair"]["recovered"] == 1


# ─── app/api/v1/llm_proxy.py ────────────────────────────────────────


def test_llm_proxy_content_length_and_budget(monkeypatch):
    from app.api.v1 import llm_proxy

    assert llm_proxy._content_length(None) == 0
    assert llm_proxy._content_length("abc") == 3
    assert llm_proxy._content_length({"a": 1}) > 0

    monkeypatch.setattr(settings, "agent_llm_proxy_max_messages", 2)
    with pytest.raises(ValueError):
        llm_proxy._validate_message_budget([{} for _ in range(3)])

    monkeypatch.setattr(settings, "agent_llm_proxy_max_messages", 10)
    monkeypatch.setattr(settings, "agent_llm_proxy_max_chars", 3)
    with pytest.raises(ValueError):
        llm_proxy._validate_message_budget([{"content": "toolong"}])
    with pytest.raises(ValueError):
        llm_proxy._validate_message_budget(
            [{"content": "ab"}, {"content": "cd"}]
        )

    monkeypatch.setattr(settings, "agent_llm_proxy_max_chars", 100)
    assert llm_proxy._validate_message_budget([{"content": "ok"}]) == [{"content": "ok"}]


def test_llm_proxy_token_and_bearer():
    from app.api.v1 import llm_proxy
    from app.core import jwt_keys

    token = llm_proxy.create_agent_llm_token("t1", "a1", 60)
    payload = llm_proxy._verify_task_token(token)
    assert payload["sub"] == "t1" and payload["agent_id"] == "a1"

    with pytest.raises(llm_proxy.HTTPException) as exc:
        llm_proxy._verify_task_token("")
    assert exc.value.status_code == 401

    with pytest.raises(llm_proxy.HTTPException):
        llm_proxy._verify_task_token("garbage")

    wrong_type = jwt_keys.encode({"type": "other", "sub": "t"})
    with pytest.raises(llm_proxy.HTTPException) as exc:
        llm_proxy._verify_task_token(wrong_type)
    assert "type" in exc.value.detail

    expired = jwt_keys.encode(
        {"type": llm_proxy.TOKEN_TYPE, "sub": "t", "exp": 1}
    )
    with pytest.raises(llm_proxy.HTTPException) as exc:
        llm_proxy._verify_task_token(expired)
    assert "expired" in exc.value.detail

    assert llm_proxy._bearer_token("Bearer abc") == "abc"
    assert llm_proxy._bearer_token("bearer  x  ") == "x"
    assert llm_proxy._bearer_token("Basic abc") == ""


@pytest.mark.asyncio
async def test_llm_proxy_rate_limit(monkeypatch):
    from app.api.v1 import llm_proxy

    monkeypatch.setattr(settings, "agent_llm_proxy_max_requests_per_minute", 0)
    await llm_proxy._enforce_rate_limit("a")

    monkeypatch.setattr(settings, "agent_llm_proxy_max_requests_per_minute", 2)

    async def count_high(_key, _window):
        return 2

    async def incr(_key, _window):
        return None

    monkeypatch.setattr(llm_proxy, "rate_limit_count", count_high)
    monkeypatch.setattr(llm_proxy, "rate_limit_incr", incr)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy._enforce_rate_limit("a")
    assert exc.value.status_code == 429

    async def count_ok(_key, _window):
        return 0

    monkeypatch.setattr(llm_proxy, "rate_limit_count", count_ok)
    await llm_proxy._enforce_rate_limit("a")

    async def count_down(_key, _window):
        raise llm_proxy.RateLimitBackendUnavailable("down")

    monkeypatch.setattr(llm_proxy, "rate_limit_count", count_down)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy._enforce_rate_limit("a")
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_llm_proxy_resolve_config(monkeypatch):
    from app.api.v1 import llm_proxy
    from app.core import llm_client

    bound = SimpleNamespace(model="bound")

    async def resolve_by_id(db, agent_id, owner_id=None):
        return bound

    monkeypatch.setattr(llm_client, "resolve_agent_config_by_id", resolve_by_id)

    class _DB:
        async def get(self, model, key):
            return SimpleNamespace(owner_id="owner-1")

    assert await llm_proxy._resolve_proxy_config(_DB(), "a1") is bound

    # agent 不存在 → owner None；按 id 取不到 → 回退注册配置
    class _DB2:
        async def get(self, model, key):
            return None

    async def resolve_none(db, agent_id, owner_id=None):
        return None

    async def resolve_registered(db, owner_id=None):
        return SimpleNamespace(model="fallback", owner=owner_id)

    monkeypatch.setattr(llm_client, "resolve_agent_config_by_id", resolve_none)
    monkeypatch.setattr(llm_proxy, "resolve_registered_agent_config", resolve_registered)
    cfg = await llm_proxy._resolve_proxy_config(_DB2(), "a1")
    assert cfg.model == "fallback"

    # 按 id 解析抛异常 → 回退
    async def resolve_boom(db, agent_id, owner_id=None):
        raise RuntimeError("lookup down")

    monkeypatch.setattr(llm_client, "resolve_agent_config_by_id", resolve_boom)
    assert (await llm_proxy._resolve_proxy_config(_DB2(), "a1")).model == "fallback"

    # 没有 agent_id：直接回退
    assert (await llm_proxy._resolve_proxy_config(None, "")).model == "fallback"


@pytest.mark.asyncio
async def test_agent_chat_endpoint_paths(monkeypatch):
    from app.api.v1 import llm_proxy

    token = llm_proxy.create_agent_llm_token("t1", "", 60)

    async def no_rate(_agent_id):
        return None

    monkeypatch.setattr(llm_proxy, "_enforce_rate_limit", no_rate)

    async def no_config(db, agent_id):
        return None

    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", no_config)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy.agent_chat(
            llm_proxy.ChatRequest(messages=[{"role": "user", "content": "hi"}]),
            x_agent_task_token=token,
            db=None,
        )
    assert exc.value.status_code == 503

    async def cfg(db, agent_id):
        return SimpleNamespace(model="m")

    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", cfg)

    async def boom_completion(*args, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", boom_completion)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy.agent_chat(
            llm_proxy.ChatRequest(messages=[{"role": "user", "content": "hi"}]),
            x_agent_task_token=token,
            db=None,
        )
    assert exc.value.status_code == 502

    async def ok_completion(*args, **kwargs):
        return "hello"

    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", ok_completion)
    result = await llm_proxy.agent_chat(
        llm_proxy.ChatRequest(messages=[{"role": "user", "content": "hi"}]),
        x_agent_task_token=token,
        db=None,
    )
    assert result == {"content": "hello", "model": "m"}

    # 带 agent_id 时触发按 Agent 限流
    rate_calls: list[str] = []

    async def track_rate(agent_id):
        rate_calls.append(agent_id)

    monkeypatch.setattr(llm_proxy, "_enforce_rate_limit", track_rate)
    agent_token = llm_proxy.create_agent_llm_token("t2", "agent-9", 60)
    result2 = await llm_proxy.agent_chat(
        llm_proxy.ChatRequest(messages=[{"role": "user", "content": "hi"}]),
        x_agent_task_token=agent_token,
        db=None,
    )
    assert result2["content"] == "hello"
    assert rate_calls == ["agent-9"]


@pytest.mark.asyncio
async def test_agent_chat_completions_direct(monkeypatch):
    from app.api.v1 import llm_proxy

    token = llm_proxy.create_agent_llm_token("t1", "", 60)

    async def cfg(db, agent_id):
        return SimpleNamespace(model="m", api_format="openai_chat")

    async def ok_completion(*args, **kwargs):
        return "hello"

    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", cfg)
    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", ok_completion)

    body = llm_proxy.OpenAICompatRequest(messages=[{"role": "user", "content": "hi"}])
    result = await llm_proxy.agent_chat_completions(
        body, authorization=f"Bearer {token}", x_agent_task_token="", db=None
    )
    assert result["object"] == "chat.completion"
    assert result["choices"][0]["message"]["content"] == "hello"

    async def boom_completion(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", boom_completion)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy.agent_chat_completions(
            body, authorization=f"Bearer {token}", x_agent_task_token="", db=None
        )
    assert exc.value.status_code == 502

    async def no_config(db, agent_id):
        return None

    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", no_config)
    with pytest.raises(llm_proxy.HTTPException) as exc:
        await llm_proxy.agent_chat_completions(
            body, authorization=f"Bearer {token}", x_agent_task_token="", db=None
        )
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_llm_proxy_via_asgi(monkeypatch):
    import httpx

    from app.api.deps import get_db
    from app.api.v1 import llm_proxy
    from app.main import app

    token = llm_proxy.create_agent_llm_token("t1", "a1", 60)

    async def no_rate(_agent_id):
        return None

    async def cfg(db, agent_id):
        return SimpleNamespace(model="m")

    async def ok_completion(*args, **kwargs):
        return "hi"

    monkeypatch.setattr(llm_proxy, "_enforce_rate_limit", no_rate)
    monkeypatch.setattr(llm_proxy, "_resolve_proxy_config", cfg)
    monkeypatch.setattr(llm_proxy, "chat_completion_with_config", ok_completion)

    async def _fake_db():
        yield None

    app.dependency_overrides[get_db] = _fake_db
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 缺令牌
            resp = await client.post(
                "/api/v1/llm/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 401

            # 流式与工具字段被拒
            resp = await client.post(
                "/api/v1/llm/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 400

            resp = await client.post(
                "/api/v1/llm/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"type": "function"}],
                },
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 400

            # 成功
            resp = await client.post(
                "/api/v1/llm/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            assert resp.json()["choices"][0]["message"]["content"] == "hi"
    finally:
        app.dependency_overrides.pop(get_db, None)
