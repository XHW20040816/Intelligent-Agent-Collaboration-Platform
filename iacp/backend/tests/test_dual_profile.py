"""双执行面回归：档位固定、Outbox、幂等、Checkpoint、通知契约与扩展隔离。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.execution_router import (
    InvalidRuntimeProfile,
    dispatch_after_commit,
    enqueue_pro_command,
    normalize_profile,
)
from app.models.base import Base
from app.models.intent import Intent
from app.models.pro import IdempotencyRecord, OutboxEvent, ProCheckpoint
from app.models.task import SubTask, Task
from app.services import task_service


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path, name="dual.db"):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _parsed():
    return {
        "subtasks": [
            {"node_id": "1", "agent_type": "code_agent", "description": "实现", "dependencies": []}
        ],
        "constraints": {"language": "python"},
    }


# ─── 1. 档位固定与校验 ────────────────────────────────────────────────

def test_profile_default_and_normalization():
    assert normalize_profile(None) == "flash"
    assert normalize_profile("PRO") == "pro"
    with pytest.raises(InvalidRuntimeProfile):
        normalize_profile("gpu")


@pytest.mark.asyncio
async def test_task_creation_persists_profile_and_execution_id(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    async with Session() as db:
        db.add(
            Intent(
                id="i-pro",
                user_input="写一个服务",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    async with Session() as db:
        task = await task_service.create_task_from_intent(
            db, "i-pro", owner_id="u-1", runtime_profile="pro"
        )
        assert task.runtime_profile == "pro"
        assert task.engine_version == "pro-langgraph-v1"
        assert task.execution_id and task.execution_id.startswith("exec-")
        assert task.state_version == 0
        assert len(task.subtasks) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_task_creation_rejects_unknown_profile(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    async with Session() as db:
        db.add(
            Intent(
                id="i-bad",
                user_input="x",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()
    async with Session() as db:
        with pytest.raises(InvalidRuntimeProfile):
            await task_service.create_task_from_intent(db, "i-bad", runtime_profile="gpu")
    await engine.dispose()


# ─── 1.1 任务分配模式固化（合同网主线 / IoA 对照实验组）──────────────


@pytest.mark.asyncio
async def test_task_creation_freezes_contract_net_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "team_mode", "central")
    monkeypatch.setattr(settings, "team_experiment_enabled", False)
    engine, Session = await _session(tmp_path, "team-central.db")
    async with Session() as db:
        db.add(
            Intent(
                id="i-central",
                user_input="写一个服务",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    async with Session() as db:
        task = await task_service.create_task_from_intent(
            db, "i-central", owner_id="u-1"
        )
        assert task.dag_definition["team"]["mode"] == "central"
        assert task.dag_definition["team"]["protocol"] == "centralized-cfp-v1"
        assert task.dag_definition["team"]["provisional"] is False
        assert all(st.input_data["team_mode"] == "central" for st in task.subtasks)
    await engine.dispose()


@pytest.mark.asyncio
async def test_task_creation_rejects_ioa_without_experiment_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "team_mode", "central")
    monkeypatch.setattr(settings, "team_experiment_enabled", False)
    engine, Session = await _session(tmp_path, "team-reject.db")
    async with Session() as db:
        db.add(
            Intent(
                id="i-reject",
                user_input="x",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    async with Session() as db:
        with pytest.raises(ValueError, match="对照实验"):
            await task_service.create_task_from_intent(
                db, "i-reject", owner_id="u-1", team_mode="im_group"
            )
    await engine.dispose()


@pytest.mark.asyncio
async def test_task_creation_accepts_ioa_in_experiment(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "team_mode", "central")
    monkeypatch.setattr(settings, "team_experiment_enabled", True)
    engine, Session = await _session(tmp_path, "team-ioa.db")
    async with Session() as db:
        db.add(
            Intent(
                id="i-ioa",
                user_input="x",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    async with Session() as db:
        task = await task_service.create_task_from_intent(
            db, "i-ioa", owner_id="u-1", team_mode="im_group"
        )
        assert task.dag_definition["team"]["mode"] == "im_group"
        assert task.dag_definition["team"]["protocol"] == "ioa-im-group-v1"
        assert task.dag_definition["team"]["provisional"] is True
        assert all(st.input_data["team_mode"] == "im_group" for st in task.subtasks)
    await engine.dispose()


# ─── 2. 路由与 Outbox ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_external_flash_dispatch_pushes_queue(monkeypatch):
    monkeypatch.setattr(settings, "execution_mode", "external")
    pushed: list[str] = []

    async def fake_push(task_id: str) -> bool:
        pushed.append(task_id)
        return True

    monkeypatch.setattr("app.core.execution_router.push_flash_task", fake_push)
    task = SimpleNamespace(id="t-1", runtime_profile="flash")
    await dispatch_after_commit(task, preclaimed=True)
    assert pushed == ["t-1"]


@pytest.mark.asyncio
async def test_pro_outbox_event_written_with_business_row(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as db:
        task = Task(
            id="t-ob",
            status="running",
            runtime_profile="pro",
            engine_version="pro-langgraph-v1",
            execution_id="exec-ob",
            state_version=0,
        )
        db.add(task)
        await db.flush()
        enqueue_pro_command(db, task, "execution.requested")
        await db.commit()

        row = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-ob"))
        ).scalar_one()
        assert row.status == "pending"
        assert row.partition_key == "t-ob"
        assert row.payload["runtime_profile"] == "pro"
        assert row.payload["execution_id"] == "exec-ob"
    await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_relay_publishes_and_marks(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    published: list[tuple[str, str]] = []

    async def fake_publish(topic, key, envelope):
        published.append((topic, key))

    monkeypatch.setattr("app.pro.outbox.publish", fake_publish)

    async with Session() as db:
        task = Task(
            id="t-rel",
            status="running",
            runtime_profile="pro",
            execution_id="exec-rel",
        )
        db.add(task)
        await db.flush()
        enqueue_pro_command(db, task, "execution.requested")
        await db.commit()

        from app.pro.outbox import relay_once

        assert await relay_once(db) == 1
        row = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-rel"))
        ).scalar_one()
        assert row.status == "published"
        assert published and published[0][0] == settings.kafka_topic_execution_requested
    await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_relay_retries_when_bus_unavailable(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    from app.pro.bus import EventBusUnavailable

    async def boom(topic, key, envelope):
        raise EventBusUnavailable("kafka down")

    monkeypatch.setattr("app.pro.outbox.publish", boom)

    async with Session() as db:
        task = Task(id="t-retry", status="running", runtime_profile="pro", execution_id="exec-r")
        db.add(task)
        await db.flush()
        enqueue_pro_command(db, task, "execution.requested")
        await db.commit()

        from app.pro.outbox import relay_once

        assert await relay_once(db) == 0
        row = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-retry"))
        ).scalar_one()
        assert row.status == "pending"
        assert row.retry_count == 1
        assert row.available_at is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_external_pro_start_commits_outbox(tmp_path, monkeypatch):
    """启动接口在同一事务里写 running + Outbox，API 重启不丢执行请求。"""
    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(settings, "execution_mode", "external")

    async def _quota(*args, **kwargs):
        return None

    monkeypatch.setattr("app.api.v1.executions.check_submit_quota", _quota)
    from app.api.v1 import executions

    request = SimpleNamespace(state=SimpleNamespace(user={"id": "u-1", "role": "user"}))
    async with Session() as db:
        db.add(
            Task(
                id="t-start",
                owner_id="u-1",
                status="pending",
                runtime_profile="pro",
                engine_version="pro-langgraph-v1",
                execution_id="exec-start",
            )
        )
        await db.commit()

    async with Session() as db:
        result = await executions.start_execution("t-start", request, db)
        assert result["runtime_profile"] == "pro"
        task = await db.get(Task, "t-start")
        assert task.status == "running"
        row = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-start"))
        ).scalar_one()
        assert row.event_type == "execution.requested"
    await engine.dispose()


@pytest.mark.asyncio
async def test_flash_start_never_writes_pro_command(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(settings, "execution_mode", "external")
    pushed: list[str] = []

    async def fake_push(task_id: str) -> bool:
        pushed.append(task_id)
        return True

    monkeypatch.setattr("app.core.execution_router.push_flash_task", fake_push)

    async def _quota(*args, **kwargs):
        return None

    monkeypatch.setattr("app.api.v1.executions.check_submit_quota", _quota)
    from app.api.v1 import executions

    request = SimpleNamespace(state=SimpleNamespace(user={"id": "u-1", "role": "user"}))
    async with Session() as db:
        db.add(
            Task(id="t-flash", owner_id="u-1", status="pending", runtime_profile="flash")
        )
        await db.commit()

    async with Session() as db:
        await executions.start_execution("t-flash", request, db)
        rows = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-flash"))
        ).scalars().all()
        assert rows == []
    assert pushed == ["t-flash"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_task_creation_is_idempotent_with_header(tmp_path, monkeypatch):
    """同一 Idempotency-Key 重试必须返回同一任务，不生成第二个 DAG。"""
    engine, Session = await _session(tmp_path)
    async with Session() as db:
        db.add(
            Intent(
                id="i-idem",
                user_input="写一个服务",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    from app.api.v1 import tasks as tasks_api
    from app.schemas.task import TaskCreate

    request = SimpleNamespace(state=SimpleNamespace(user={"id": "u-1", "role": "user"}))

    async with Session() as db:
        first = await tasks_api.create_task(
            TaskCreate(intent_id="i-idem", runtime_profile="pro"),
            request,
            db,
            idempotency_key="same-key",
        )
        second = await tasks_api.create_task(
            TaskCreate(intent_id="i-idem", runtime_profile="pro"),
            request,
            db,
            idempotency_key="same-key",
        )
        assert first["id"] == second["id"]
        count = len((await db.execute(select(Task).where(Task.intent_id == "i-idem"))).scalars().all())
        assert count == 1
    await engine.dispose()


# ─── 3. Pro Worker / 通知契约 ────────────────────────────────────────

@pytest.mark.asyncio
async def test_pro_worker_rejects_flash_command(monkeypatch):
    from app.workers import pro_worker

    called: list[str] = []

    async def fake_run(task_id, preclaimed=False):
        called.append(task_id)

    monkeypatch.setattr("app.workers.pro_worker.run_pro_execution", fake_run)
    await pro_worker._handle_requested(
        {"payload": {"runtime_profile": "flash", "task_id": "t-x"}, "aggregate_id": "t-x"}
    )
    assert called == []


@pytest.mark.asyncio
async def test_notification_worker_emits_unified_schema(monkeypatch):
    from app.workers import notification_worker

    captured: list[dict] = []

    async def fake_task_status(task_id, status, extra=None):
        captured.append({"task_id": task_id, "status": status, **(extra or {})})

    async def not_seen(event_id):
        return False

    monkeypatch.setattr(notification_worker, "publish_task_status", fake_task_status)
    monkeypatch.setattr(notification_worker, "_already_seen", not_seen)

    await notification_worker._handle(
        {
            "event_id": "evt-1",
            "payload": {
                "task_id": "t-n",
                "runtime_profile": "pro",
                "status": "completed",
                "state_version": 7,
                "engine_version": "pro-langgraph-v1",
            },
        }
    )
    assert captured == [
        {
            "task_id": "t-n",
            "status": "completed",
            "event_id": "evt-1",
            "runtime_profile": "pro",
            "engine_version": "pro-langgraph-v1",
            "state_version": 7,
            "trace_id": None,
            "node_id": None,
            "agent_type": None,
            "occurred_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_notification_worker_drops_duplicate_event(monkeypatch):
    from app.workers import notification_worker

    called: list[str] = []

    async def fake_task_status(*args, **kwargs):
        called.append("x")

    async def seen(event_id):
        return True

    monkeypatch.setattr(notification_worker, "publish_task_status", fake_task_status)
    monkeypatch.setattr(notification_worker, "_already_seen", seen)
    await notification_worker._handle(
        {"event_id": "evt-dup", "payload": {"runtime_profile": "pro", "task_id": "t"}}
    )
    assert called == []


# ─── 4. 幂等与 Checkpoint ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_idempotency_begin_complete(tmp_path):
    engine, Session = await _session(tmp_path)
    from app.pro import idempotency

    async with Session() as db:
        row, first = await idempotency.begin(db, "exec-1:1:0", owner_id="u-1")
        assert first is True and row.status == "processing"
        _, second = await idempotency.begin(db, "exec-1:1:0")
        assert second is False
        await idempotency.complete(db, "exec-1:1:0", {"output": {"files": {}}})
        rec = (
            await db.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "exec-1:1:0"
                )
            )
        ).scalar_one()
        assert rec.status == "completed"
    await engine.dispose()


@pytest.mark.asyncio
async def test_checkpoint_roundtrip(tmp_path):
    engine, Session = await _session(tmp_path)
    from app.pro import checkpoint

    async with Session() as db:
        await checkpoint.save(
            db,
            execution_id="exec-c",
            task_id="t-c",
            state_version=1,
            state={"current_node": "invoke_agent", "done": False},
        )
        loaded = await checkpoint.load(db, "exec-c")
        assert loaded["current_node"] == "invoke_agent"
        await checkpoint.save(
            db,
            execution_id="exec-c",
            task_id="t-c",
            state_version=2,
            state={"current_node": "done", "done": True},
        )
        loaded = await checkpoint.load(db, "exec-c")
        assert loaded["state_version"] == 2 and loaded["current_node"] == "done"
    await engine.dispose()


def test_graph_pick_next_respects_dependencies():
    from app.pro.graph import _pick_next

    done = SubTask(node_id="1", status="completed", dependencies=[], description="a")
    ready = SubTask(node_id="2", status="pending", dependencies=["1"], description="b")
    blocked = SubTask(node_id="3", status="pending", dependencies=["9"], description="c")
    node, why = _pick_next([done, ready])
    assert why == "ready" and node.node_id == "2"
    _, why = _pick_next([done, blocked])
    assert why == "blocked"
    _, why = _pick_next([done])
    assert why == "done"


# ─── 4.5 Pro 图执行与恢复 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pro_graph_plan_review_writes_backend_to_checkpoint(tmp_path, monkeypatch):
    """图内计划审查串联探针：规划/审查节点 → plan_backend → Checkpoint。

    此前探针只单独验证 ``plan_with_review``，图的 ``build_or_load_plan`` 节点
    没有一条用例把两者串起来；这里打开 ``pro_plan_review_enabled``，走真实的
    节点函数并回读 Checkpoint，防止节点字段改名或没写回状态。
    """
    engine, Session = await _session(tmp_path, name="plan-review.db")
    from app.pro import checkpoint as checkpoint_store
    from app.pro import extensions, graph

    async def fake_config(owner_id):
        return SimpleNamespace(model="fake-model", api_key="sk-test", base_url="")

    async def fake_plan_with_review(topic, context, call_model, **kwargs):
        assert "任务规划确认" in topic
        return {
            "backend": "autogen-agentchat",
            "rounds": 1,
            "accepted": True,
            "degraded": "",
            "plan": "阶段一：确认输入\n阶段二：执行",
        }

    monkeypatch.setattr(settings, "pro_plan_review_enabled", True)
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "_pro_extension_model_config", fake_config)
    monkeypatch.setattr(extensions, "plan_with_review", fake_plan_with_review)

    async with Session() as db:
        db.add(
            Task(
                id="t-review",
                owner_id="u-1",
                status="running",
                runtime_profile="pro",
                engine_version="pro-langgraph-v1",
                execution_id="exec-review",
                state_version=1,
                dag_definition={"nodes": [], "edges": []},
            )
        )
        await db.commit()

    state = {
        "task_id": "t-review",
        "owner_id": "u-1",
        "execution_id": "exec-review",
        "current_node": "build_or_load_plan",
        "done": False,
        "skip_invoke": False,
        "plan_reviewed": False,
        "node_results": {},
    }
    out = await graph._phase_build_or_load_plan(state)
    assert out["plan_backend"] == "autogen-agentchat"
    assert out["node_results"]["__plan_review__"]["status"] == "ok"
    assert out["node_results"]["__plan_review__"]["accepted"] is True

    async with Session() as db:
        saved = await checkpoint_store.load(db, "exec-review")
        assert saved["plan_backend"] == "autogen-agentchat"
        assert saved["node_results"]["__plan_review__"]["backend"] == "autogen-agentchat"
    await engine.dispose()


@pytest.mark.asyncio
async def test_pro_graph_runs_nodes_and_writes_checkpoint(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    from app.core import execution_engine
    from app.pro import checkpoint as checkpoint_store
    from app.pro import graph

    executed: list[str] = []

    async def fake_execute(task_id, subtask_id, owner_id=""):
        executed.append(subtask_id)
        async with Session() as db:
            st = await db.get(SubTask, subtask_id)
            st.status = "completed"
            st.output_data = {"files": {"a.py": "print(1)"}}
            await db.commit()

    async def noop(*args, **kwargs):
        return None

    async def false_cancel(*args, **kwargs):
        return False

    async def fake_lock(*args, **kwargs):
        return "lock-token"

    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(execution_engine, "_execute_subtask_isolated", fake_execute)
    monkeypatch.setattr(execution_engine, "_finalize_project", noop)
    monkeypatch.setattr(execution_engine, "_notify_terminal", noop)
    monkeypatch.setattr(execution_engine, "_settle_aborted_project", noop)
    monkeypatch.setattr(graph, "touch_task_heartbeat", noop)
    monkeypatch.setattr(graph, "check_cancellation", false_cancel)
    monkeypatch.setattr(graph, "acquire_lock", fake_lock)
    monkeypatch.setattr(graph, "release_lock", noop)
    monkeypatch.setattr(graph, "clear_cancellation", noop)
    monkeypatch.setattr(graph, "clear_task_heartbeat", noop)
    monkeypatch.setattr(graph, "langgraph_available", lambda: False)

    async with Session() as db:
        db.add(
            Task(
                id="t-pro",
                owner_id="u-1",
                status="pending",
                runtime_profile="pro",
                engine_version="pro-langgraph-v1",
                execution_id="exec-pro",
                dag_definition={"nodes": [], "edges": []},
            )
        )
        db.add(
            SubTask(
                id="st-1", task_id="t-pro", node_id="1", description="实现",
                status="pending", dependencies=[], input_data={},
            )
        )
        await db.commit()

    result = await graph.run_pro_execution("t-pro")
    assert result["status"] == "completed"
    assert executed == ["st-1"]

    async with Session() as db:
        task = await db.get(Task, "t-pro")
        st = await db.get(SubTask, "st-1")
        assert task.status == "completed"
        assert st.status == "completed"
        state = await checkpoint_store.load(db, "exec-pro")
        assert state["node_results"]["1"] == "completed"
        assert state["state_version"] >= 1
        events = (
            await db.execute(select(OutboxEvent).where(OutboxEvent.aggregate_id == "t-pro"))
        ).scalars().all()
        assert any(e.payload.get("status") == "completed" for e in events)
        rec = (
            await db.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "exec-pro:1:0"
                )
            )
        ).scalar_one()
        assert rec.status == "completed"
    await engine.dispose()


@pytest.mark.asyncio
async def test_pro_graph_resumes_without_rerunning_completed_nodes(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    from app.core import execution_engine
    from app.pro import checkpoint as checkpoint_store
    from app.pro import graph

    executed: list[str] = []

    async def fake_execute(task_id, subtask_id, owner_id=""):
        executed.append(subtask_id)
        async with Session() as db:
            st = await db.get(SubTask, subtask_id)
            st.status = "completed"
            await db.commit()

    async def noop(*args, **kwargs):
        return None

    async def false_cancel(*args, **kwargs):
        return False

    async def fake_lock(*args, **kwargs):
        return "lock-token"

    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(execution_engine, "_execute_subtask_isolated", fake_execute)
    monkeypatch.setattr(execution_engine, "_finalize_project", noop)
    monkeypatch.setattr(execution_engine, "_notify_terminal", noop)
    monkeypatch.setattr(execution_engine, "_settle_aborted_project", noop)
    monkeypatch.setattr(graph, "touch_task_heartbeat", noop)
    monkeypatch.setattr(graph, "check_cancellation", false_cancel)
    monkeypatch.setattr(graph, "acquire_lock", fake_lock)
    monkeypatch.setattr(graph, "release_lock", noop)
    monkeypatch.setattr(graph, "clear_cancellation", noop)
    monkeypatch.setattr(graph, "clear_task_heartbeat", noop)
    monkeypatch.setattr(graph, "langgraph_available", lambda: False)

    async with Session() as db:
        db.add(
            Task(
                id="t-resume",
                status="running",
                runtime_profile="pro",
                execution_id="exec-resume",
                dag_definition={"nodes": [], "edges": []},
            )
        )
        db.add(
            SubTask(
                id="st-a", task_id="t-resume", node_id="1", description="已完成",
                status="completed", dependencies=[], input_data={},
            )
        )
        db.add(
            SubTask(
                id="st-b", task_id="t-resume", node_id="2", description="待执行",
                status="pending", dependencies=["1"], input_data={},
            )
        )
        await db.commit()
        await checkpoint_store.save(
            db,
            execution_id="exec-resume",
            task_id="t-resume",
            state_version=3,
            state={"node_results": {"1": "completed"}, "repair_count": 1},
        )

    await graph.run_pro_execution("t-resume", preclaimed=True)
    assert executed == ["st-b"]  # 已完成节点不重复执行

    async with Session() as db:
        task = await db.get(Task, "t-resume")
        assert task.status == "completed"
        state = await checkpoint_store.load(db, "exec-resume")
        assert state["node_results"] == {"1": "completed", "2": "completed"}
        assert state["repair_count"] == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_pro_graph_marks_task_failed_when_subtask_failed(tmp_path, monkeypatch):
    """有失败节点时不能因为"没有待执行节点"就误判 completed。"""
    engine, Session = await _session(tmp_path)
    from app.core import execution_engine
    from app.pro import graph

    async def noop(*args, **kwargs):
        return None

    async def false_cancel(*args, **kwargs):
        return False

    async def fake_lock(*args, **kwargs):
        return "lock-token"

    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(execution_engine, "_finalize_project", noop)
    monkeypatch.setattr(execution_engine, "_notify_terminal", noop)
    monkeypatch.setattr(execution_engine, "_settle_aborted_project", noop)
    monkeypatch.setattr(graph, "touch_task_heartbeat", noop)
    monkeypatch.setattr(graph, "check_cancellation", false_cancel)
    monkeypatch.setattr(graph, "acquire_lock", fake_lock)
    monkeypatch.setattr(graph, "release_lock", noop)
    monkeypatch.setattr(graph, "clear_cancellation", noop)
    monkeypatch.setattr(graph, "clear_task_heartbeat", noop)
    monkeypatch.setattr(graph, "langgraph_available", lambda: False)

    async with Session() as db:
        db.add(
            Task(
                id="t-failed",
                status="running",
                runtime_profile="pro",
                execution_id="exec-failed",
            )
        )
        db.add(
            SubTask(
                id="st-ok", task_id="t-failed", node_id="1", description="ok",
                status="completed", dependencies=[],
            )
        )
        db.add(
            SubTask(
                id="st-bad", task_id="t-failed", node_id="2", description="bad",
                status="failed", dependencies=[], error_message="compile error",
            )
        )
        await db.commit()

    await graph.run_pro_execution("t-failed", preclaimed=True)
    async with Session() as db:
        task = await db.get(Task, "t-failed")
        assert task.status == "failed"
    await engine.dispose()


# ─── 5. 扩展隔离 ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_neo4j_disabled_is_noop(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", False)
    assert (await extensions.sync_ontology_event({"concept_id": "c1"}))["status"] == "skipped"
    result = await extensions.trace_concept("c1")
    assert result["enabled"] is False and result["nodes"] == []


@pytest.mark.asyncio
async def test_autogen_debate_respects_round_limit(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_autogen_enabled", False)
    calls: list[str] = []

    async def fake_model(messages):
        body = messages[-1]["content"]
        calls.append(body)
        return "仍有缺口，需要修订"

    result = await extensions.plan_with_review("做一个服务", "背景", fake_model, max_rounds=2)
    assert result["rounds"] == 2
    assert result["accepted"] is False
    assert result["backend"] == "builtin-debate"
    assert len(calls) == 5  # 初稿 + 2 次审查 + 2 次修订


@pytest.mark.asyncio
async def test_crewai_document_matches_doc_contract(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_crewai_enabled", False)

    async def fake_model(messages):
        role = messages[0]["content"]
        if "架构师" in role:
            return "# 提纲"
        if "审查" in role:
            return "补充错误处理"
        return "# 最终文档\n正文"

    result = await extensions.generate_document("用户服务", "背景", fake_model)
    assert list(result["files"]) == ["docs/document.md"]
    assert result["language"] == "markdown"
    assert result["pipeline"] == "builtin-flow"
    assert result["stages"] == ["outline", "draft", "review", "revise"]
    assert result["files"]["docs/document.md"].startswith("# 最终文档")


# ─── 7. 保留期清理与 Stream ACK 语义 ─────────────────────────────────

@pytest.mark.asyncio
async def test_pro_retention_purges_only_expired_rows(tmp_path):
    from datetime import timedelta

    from app.services.pro_retention import purge_pro_data

    engine, Session = await _session(tmp_path, "retention.db")
    now = _now()
    async with Session() as db:
        db.add(
            IdempotencyRecord(
                idempotency_key="old", status="completed", expires_at=now - timedelta(days=1)
            )
        )
        db.add(
            IdempotencyRecord(
                idempotency_key="fresh", status="completed", expires_at=now + timedelta(days=1)
            )
        )
        for event_id, status in (("old-pub", "published"), ("old-pending", "pending")):
            db.add(
                OutboxEvent(
                    event_id=event_id,
                    event_type="task.status_changed",
                    aggregate_id="t-1",
                    partition_key="t-1",
                    payload={},
                    status=status,
                    created_at=now - timedelta(days=10),
                )
            )
        for exec_id, updated in (("exec-old", now - timedelta(days=40)), ("exec-new", now)):
            db.add(
                ProCheckpoint(
                    execution_id=exec_id,
                    task_id="t-1",
                    state_version=1,
                    graph_state={},
                    updated_at=updated,
                )
            )
        await db.commit()

    stats = await purge_pro_data(session_factory=Session)
    assert stats["idempotency_deleted"] == 1
    assert stats["outbox_deleted"] == 1
    assert stats["checkpoints_deleted"] == 1

    async with Session() as db:
        keys = {r.idempotency_key for r in (await db.execute(select(IdempotencyRecord))).scalars()}
        assert keys == {"fresh"}
        events = {r.event_id for r in (await db.execute(select(OutboxEvent))).scalars()}
        assert events == {"old-pending"}  # pending 不清理
        checkpoints = {
            r.execution_id for r in (await db.execute(select(ProCheckpoint))).scalars()
        }
        assert checkpoints == {"exec-new"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_stream_consumer_does_not_ack_on_cancellation():
    """进程关闭中断处理时不能 ACK，否则命令会永久丢失。"""
    from app.pro.bus import _process_stream_message

    class FakeRedis:
        def __init__(self):
            self.acked: list[str] = []
            self.dlq: list[dict] = []

        async def xack(self, stream, group, msg_id):
            self.acked.append(msg_id)

        async def xadd(self, stream, fields, **kwargs):
            self.dlq.append(fields)

    async def cancel_handler(envelope):
        raise asyncio.CancelledError

    async def ok_handler(envelope):
        return None

    async def boom_handler(envelope):
        raise RuntimeError("db down")

    r = FakeRedis()
    with pytest.raises(asyncio.CancelledError):
        await _process_stream_message(
            r, "s", "g", "m-1", {"payload": "{}"}, cancel_handler, "topic"
        )
    assert r.acked == []

    await _process_stream_message(
        r, "s", "g", "m-2", {"payload": "{}"}, ok_handler, "topic"
    )
    assert r.acked == ["m-2"]

    await _process_stream_message(
        r, "s", "g", "m-3", {"payload": "{}"}, boom_handler, "topic"
    )
    assert r.acked == ["m-2", "m-3"]
    assert len(r.dlq) == 1
