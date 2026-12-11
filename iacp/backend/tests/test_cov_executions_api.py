"""执行启动 / 续跑 / 取消接口的分支覆盖。"""
from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.time_utils import utcnow
from app.db import async_session, engine
from app.main import app

BASE = "http://testserver"


def _u(prefix: str = "cove") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _device_headers() -> dict:
    return {"X-Device-Id": f"cove-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client, username, password):
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with _make_client() as client:
        await _login(client, "admin", "Admin@12345")
        yield client
    await engine.dispose()


async def _insert(model_cls, **kwargs):
    async with async_session() as db:
        row = model_cls(**kwargs)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def _purge(model_cls, *conditions):
    async with async_session() as db:
        await db.execute(delete(model_cls).where(*conditions))
        await db.commit()


@pytest.mark.asyncio
async def test_start_execution_all_branches(admin_client, seed_users, monkeypatch):
    import app.api.v1.executions as mod
    from app.models.task import Task

    async def _quota(*args, **kwargs):
        return None

    dispatched: list[str] = []
    enqueued: list[str] = []

    async def _dispatch(task, preclaimed=False):
        dispatched.append(task.id)

    monkeypatch.setattr(mod, "check_submit_quota", _quota)
    monkeypatch.setattr(mod, "dispatch_after_commit", _dispatch)
    monkeypatch.setattr(mod, "is_external_mode", lambda: True)
    monkeypatch.setattr(
        mod,
        "enqueue_pro_command",
        lambda db, task, event, extra=None: enqueued.append(event),
    )

    missing = await admin_client.post(f"/api/v1/executions/{uuid.uuid4().hex}/start")
    assert missing.status_code == 404

    running = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="running",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{running.id}/start")
        ).status_code == 409
    finally:
        await _purge(Task, Task.id == running.id)

    done = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{done.id}/start")
        ).status_code == 400
    finally:
        await _purge(Task, Task.id == done.id)

    pending = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="pending",
        runtime_profile="pro",
    )
    try:
        started = await admin_client.post(f"/api/v1/executions/{pending.id}/start")
        assert started.status_code == 200, started.text
        assert started.json()["runtime_profile"] == "pro"
        assert dispatched == [pending.id]
        assert enqueued == ["execution.requested"]
    finally:
        await _purge(Task, Task.id == pending.id)


@pytest.mark.asyncio
async def test_resume_execution_branches(admin_client, seed_users, monkeypatch):
    import app.api.v1.executions as mod
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import SubTask, Task

    async def _quota(*args, **kwargs):
        return None

    async def _lock(*args, **kwargs):
        return "token"

    async def _release(*args, **kwargs):
        return None

    async def _clear(*args, **kwargs):
        return None

    async def _dispatch(task, preclaimed=False):
        return None

    enqueued: list[str] = []
    monkeypatch.setattr(mod, "check_submit_quota", _quota)
    monkeypatch.setattr(mod, "acquire_lock", _lock)
    monkeypatch.setattr(mod, "release_lock", _release)
    monkeypatch.setattr(mod, "clear_cancellation", _clear)
    monkeypatch.setattr(mod, "dispatch_after_commit", _dispatch)
    monkeypatch.setattr(mod, "is_external_mode", lambda: True)
    monkeypatch.setattr(
        mod,
        "enqueue_pro_command",
        lambda db, task, event, extra=None: enqueued.append(event),
    )
    assert (
        await admin_client.post(f"/api/v1/executions/{uuid.uuid4().hex}/resume")
    ).status_code == 404

    running = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="running",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{running.id}/resume")
        ).status_code == 409
    finally:
        await _purge(Task, Task.id == running.id)

    blocked = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="queued",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{blocked.id}/resume")
        ).status_code == 400
    finally:
        await _purge(Task, Task.id == blocked.id)

    # 完成但无关联项目
    done_no_project = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(
                f"/api/v1/executions/{done_no_project.id}/resume"
            )
        ).status_code == 400
    finally:
        await _purge(Task, Task.id == done_no_project.id)

    project = await _insert(
        Project,
        name=_u("p"),
        owner_id=None,
        files=[],
        file_count=0,
        total_size=0,
        status="broken",
        status_detail={"broken_nodes": ["n1"], "broken_files": ["a.py"]},
        verify={"stages": [{"errors": ["E1", "E2"]}]},
    )
    intent = await _insert(
        Intent, user_input=_u("i"), owner_id=None, status="parsed", project_id=project.id
    )
    task = await _insert(
        Task,
        intent_id=intent.id,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
        runtime_profile="pro",
        state_version=2,
    )
    sub = await _insert(
        SubTask,
        task_id=task.id,
        node_id="n1",
        description="n1",
        status="failed",
        input_data={"x": 1, "_repair_hint": "stale"},
    )
    try:
        resumed = await admin_client.post(f"/api/v1/executions/{task.id}/resume")
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["mode"] == "repair_broken"
        assert resumed.json()["resumed_nodes"] == ["n1"]
        assert enqueued == ["execution.requested"]
        async with async_session() as db:
            fresh = (
                await db.execute(select(SubTask).where(SubTask.id == sub.id))
            ).scalar_one()
            assert "_repair_hint" in (fresh.input_data or {})
            assert "E1" in fresh.input_data["_repair_hint"]
    finally:
        await _purge(SubTask, SubTask.task_id == task.id)
        await _purge(Task, Task.id == task.id)
        await _purge(Intent, Intent.id == intent.id)
        await _purge(Project, Project.id == project.id)

    # 失败任务但没有可重跑节点
    task2 = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="failed",
        runtime_profile="flash",
    )
    await _insert(
        SubTask, task_id=task2.id, node_id="n2", description="n2", status="completed"
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{task2.id}/resume")
        ).status_code == 409
    finally:
        await _purge(SubTask, SubTask.task_id == task2.id)
        await _purge(Task, Task.id == task2.id)


@pytest.mark.asyncio
async def test_cancel_execution_branches(admin_client, seed_users, monkeypatch):
    import app.api.v1.executions as mod
    from app.models.agent import Agent
    from app.models.message import Message
    from app.models.task import SubTask, Task

    async def _signal(*args, **kwargs):
        return None

    async def _publish(*args, **kwargs):
        return None

    monkeypatch.setattr(mod, "signal_cancel", _signal)
    monkeypatch.setattr(mod, "publish_task_status", _publish)
    monkeypatch.setattr(mod, "publish_subtask_status", _publish)
    monkeypatch.setattr(mod, "is_external_mode", lambda: True)
    monkeypatch.setattr(
        mod, "enqueue_pro_command", lambda db, task, event, extra=None: None
    )

    assert (
        await admin_client.post(f"/api/v1/executions/{uuid.uuid4().hex}/cancel")
    ).status_code == 404

    done = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
        runtime_profile="flash",
    )
    try:
        assert (
            await admin_client.post(f"/api/v1/executions/{done.id}/cancel")
        ).status_code == 400
    finally:
        await _purge(Task, Task.id == done.id)

    agent = await _insert(
        Agent,
        name=_u("agent"),
        type="code",
        model="",
        api_format="openai_chat",
        api_key_hash="",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="",
        endpoint="",
        status="busy",
        owner_id=None,
        # 取消后只有心跳新鲜的 Agent 才回 online（过期/无心跳直接 offline）
        last_heartbeat=utcnow(),
    )
    task = await _insert(
        Task,
        intent_id=None,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="running",
        runtime_profile="pro",
        state_version=1,
    )
    await _insert(
        SubTask,
        task_id=task.id,
        agent_id=agent.id,
        node_id="n1",
        description="n1",
        status="running",
    )
    await _insert(
        SubTask,
        task_id=task.id,
        node_id="n2",
        description="n2",
        status="waiting",
        agent_id=None,
    )
    try:
        resp = await admin_client.post(f"/api/v1/executions/{task.id}/cancel")
        assert resp.status_code == 200, resp.text
        async with async_session() as db:
            fresh_task = await db.get(Task, task.id)
            fresh_agent = await db.get(Agent, agent.id)
            subs = (
                await db.execute(select(SubTask).where(SubTask.task_id == task.id))
            ).scalars().all()
            messages = (
                await db.execute(select(Message).where(Message.session_id == task.id))
            ).scalars().all()
        assert fresh_task.status == "cancelled"
        assert fresh_agent.status == "online"
        assert {s.status for s in subs} == {"cancelled"}
        assert any(m.performative == "CANCEL" for m in messages)
    finally:
        await _purge(Message, Message.session_id == task.id)
        await _purge(SubTask, SubTask.task_id == task.id)
        await _purge(Task, Task.id == task.id)
        await _purge(Agent, Agent.id == agent.id)


@pytest.mark.asyncio
async def test_cancel_remote_agent_unreachable_is_best_effort(seed_users, monkeypatch):
    """远程 Agent 不可达时取消通知只记告警，不能反过来让取消请求失败。"""
    import app.api.v1.executions as mod
    from app.models.agent import Agent

    class _UnreachableClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError("agent unreachable")

    agent = await _insert(
        Agent,
        name=_u("unreachable"),
        type="code",
        model="",
        api_format="openai_chat",
        api_key_hash="",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="",
        endpoint="http://127.0.0.1:9",
        status="busy",
        owner_id=None,
    )
    try:
        monkeypatch.setattr(mod.httpx, "AsyncClient", _UnreachableClient)
        async with async_session() as db:
            # 不应抛出，通知失败只留 warning 日志
            await mod._cancel_remote_agents(db, _u("task"), {agent.id})
    finally:
        await _purge(Agent, Agent.id == agent.id)
