"""API 路由层行覆盖率补充。

目标模块：agents / projects / websocket / executions / uploads / skills /
intents / knowledge / roles / messages。

约定：
- 全部通过 ASGI 内存客户端访问，登录态用 HttpOnly Cookie 保持；
- 外部依赖（LLM、沙箱验证、病毒扫描、RAG）一律 monkeypatch 打桩；
- 每个用例自建数据并尽量清理，不依赖执行顺序。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import uuid
import zipfile
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core import redis_client
from app.core.time_utils import utcnow
from app.db import async_session
from app.main import app

BASE = "http://testserver"


# ─── 基础夹具与工具 ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_redis_pool():
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield


def _u(prefix: str = "cov") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _device_headers() -> dict:
    return {"X-Device-Id": f"cov-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client: httpx.AsyncClient, username: str, password: str) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def admin_client(seed_users):
    # 不在用例结束时 dispose 全局连接池：同一用例常常同时用 demo_client，
    # 先结束的那个会把对方还在用的连接一起丢掉（GC 时报
    # "non-checked-in connection"）。池在 conftest 的会话收尾统一释放。
    async with _make_client() as client:
        await _login(client, "admin", "Admin@12345")
        yield client


@pytest_asyncio.fixture
async def demo_client(seed_users):
    async with _make_client() as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client


async def _cleanup(model, *conditions) -> None:
    async with async_session() as db:
        await db.execute(delete(model).where(*conditions))
        await db.commit()


async def _make_agent(
    name: str | None = None,
    *,
    owner_id: str | None = None,
    status: str = "online",
    endpoint: str = "",
    auth_token_enc: str = "",
    last_heartbeat=None,
) -> object:
    from app.models.agent import Agent

    async with async_session() as db:
        agent = Agent(
            name=name or _u("agent"),
            type="code",
            model="",
            api_format="openai_chat",
            api_key_hash="",
            api_key_prefix="",
            base_url="",
            capabilities=[],
            description="",
            endpoint=endpoint,
            status=status,
            last_heartbeat=last_heartbeat,
            auth_token_enc=auth_token_enc,
            owner_id=owner_id,
        )
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        return agent


async def _make_project(
    owner_id: str | None,
    *,
    name: str | None = None,
    files: list[dict] | None = None,
    status: str = "ready",
    status_detail: dict | None = None,
    verify: dict | None = None,
):
    from app.models.project import Project

    async with async_session() as db:
        project = Project(
            name=name or _u("project"),
            description="",
            owner_id=owner_id,
            files=files or [],
            file_count=len(files or []),
            total_size=sum(int(f.get("size") or 0) for f in (files or [])),
            status=status,
            status_detail=status_detail or {},
            verify=verify or {},
        )
        db.add(project)
        await db.commit()
        await db.refresh(project)
        return project


async def _make_intent(
    owner_id: str | None,
    *,
    project_id: str | None = None,
    user_input: str = "写一个登录页面",
    status: str = "parsed",
    request_key: str | None = None,
):
    from app.models.intent import Intent

    async with async_session() as db:
        intent = Intent(
            user_input=user_input,
            project_id=project_id,
            owner_id=owner_id,
            status=status,
            request_key=request_key,
            parsed={"intent_type": "code_generation", "subtasks": []},
        )
        db.add(intent)
        await db.commit()
        await db.refresh(intent)
        return intent


async def _make_task(
    owner_id: str | None,
    *,
    intent_id: str | None = None,
    status: str = "pending",
    runtime_profile: str = "flash",
):
    from app.models.task import Task

    async with async_session() as db:
        task = Task(
            intent_id=intent_id,
            owner_id=owner_id,
            dag_definition={},
            status=status,
            runtime_profile=runtime_profile,
            engine_version="flash-dag-v1" if runtime_profile != "pro" else "pro-langgraph-v1",
            execution_id=f"exec-{uuid.uuid4().hex}",
            state_version=0,
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task


async def _make_subtask(
    task_id: str,
    *,
    agent_id: str | None = None,
    node_id: str = "n1",
    status: str = "pending",
):
    from app.models.task import SubTask

    async with async_session() as db:
        st = SubTask(
            task_id=task_id,
            agent_id=agent_id,
            node_id=node_id,
            description="node",
            status=status,
            input_data={},
        )
        db.add(st)
        await db.commit()
        await db.refresh(st)
        return st


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


# ─── agents.py ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agents_admin_full_lifecycle(admin_client):
    name = _u("AdminAgent")
    created = await admin_client.post(
        "/api/v1/agents",
        json={
            "name": name,
            "type": "code",
            "model": "gpt-4o-mini",
            "api_format": "openai_chat",
            "api_key": "sk-admin-secret-1234",
            "base_url": "http://127.0.0.1:11434",
            "description": "管理员创建",
            "capabilities": [{"name": "code", "description": "写代码"}],
            "endpoint": "http://127.0.0.1:18001",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    agent_id = body["id"]
    assert body["api_key"] == "sk-admin-secret-1234"
    assert body["status"] == "online"

    try:
        detail = await admin_client.get(f"/api/v1/agents/{agent_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == agent_id

        updated = await admin_client.put(
            f"/api/v1/agents/{agent_id}",
            json={
                "name": name + "-v2",
                "type": "CODE",
                "model": "gpt-4o",
                "api_format": "anthropic_messages",
                "api_key": "sk-new-secret-9999",
                "base_url": "",
                "description": "更新后",
                "capabilities": [{"name": "review", "description": "评审"}],
                "endpoint": "",
            },
        )
        assert updated.status_code == 200, updated.text
        updated_body = updated.json()
        assert updated_body["name"] == name + "-v2"
        assert updated_body["api_format"] == "anthropic_messages"
        assert updated_body["model"] == "gpt-4o"
        assert updated_body["capabilities"][0]["name"] == "review"

        listed = await admin_client.get("/api/v1/agents", params={"page": 1, "page_size": 5})
        assert listed.status_code == 200, listed.text
        assert any(a["id"] == agent_id for a in listed.json())

        bad_page = await admin_client.get("/api/v1/agents", params={"page": 0})
        assert bad_page.status_code == 422, bad_page.text

        deleted = await admin_client.delete(f"/api/v1/agents/{agent_id}")
        assert deleted.status_code == 200, deleted.text
        gone = await admin_client.get(f"/api/v1/agents/{agent_id}")
        assert gone.status_code == 404, gone.text
    finally:
        from app.models.agent import Agent

        await _cleanup(Agent, Agent.id == agent_id)


@pytest.mark.asyncio
async def test_agents_admin_validation_and_not_found(admin_client):
    invalid_endpoint = await admin_client.post(
        "/api/v1/agents",
        json={"name": _u("A"), "type": "code", "endpoint": "http://8.8.8.8:9000"},
    )
    assert invalid_endpoint.status_code == 400, invalid_endpoint.text

    invalid_scheme = await admin_client.post(
        "/api/v1/agents",
        json={"name": _u("A"), "type": "code", "endpoint": "ftp://127.0.0.1/x"},
    )
    assert invalid_scheme.status_code == 400, invalid_scheme.text

    metadata_base = await admin_client.post(
        "/api/v1/agents",
        json={
            "name": _u("A"),
            "type": "code",
            "endpoint": "",
            "base_url": "http://169.254.169.254/latest/meta-data",
        },
    )
    assert metadata_base.status_code == 400, metadata_base.text

    missing = await admin_client.put(
        f"/api/v1/agents/{_u('none')}", json={"name": "x"}
    )
    assert missing.status_code == 404, missing.text

    unknown = await admin_client.get(f"/api/v1/agents/{_u('none')}")
    assert unknown.status_code == 404, unknown.text


@pytest.mark.asyncio
async def test_agents_put_validation_rolls_back(admin_client):
    agent = await _make_agent(status="online", endpoint="http://127.0.0.1:18011")
    try:
        bad_ep = await admin_client.put(
            f"/api/v1/agents/{agent.id}",
            json={"endpoint": "http://169.254.169.254/x"},
        )
        assert bad_ep.status_code == 400, bad_ep.text

        bad_base = await admin_client.put(
            f"/api/v1/agents/{agent.id}",
            json={"base_url": "ftp://api.example.com"},
        )
        assert bad_base.status_code == 400, bad_base.text
    finally:
        from app.models.agent import Agent

        await _cleanup(Agent, Agent.id == agent.id)


@pytest.mark.asyncio
async def test_agents_self_registration_and_heartbeat(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "agent_token", "cov-shared-token")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        no_token = await anon.post(
            "/api/v1/agents",
            json={"name": _u("Self"), "type": "code", "endpoint": "http://127.0.0.1:19001"},
        )
        assert no_token.status_code == 401, no_token.text

        wrong = await anon.post(
            "/api/v1/agents",
            json={"name": _u("Self"), "type": "code"},
            headers={"X-Agent-Token": "wrong"},
        )
        assert wrong.status_code == 401, wrong.text

        name = _u("SelfAgent")
        created = await anon.post(
            "/api/v1/agents",
            json={
                "name": name,
                "type": "code",
                "endpoint": "http://127.0.0.1:19001",
                "api_key": "sk-should-be-ignored",
                "base_url": "http://evil.example",
            },
            headers={"X-Agent-Token": "cov-shared-token"},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        agent_id = body["id"]
        token = body["agent_token"]
        assert token
        assert body["status"] == "pending"
        assert body["api_key_masked"] == ""

        try:
            heartbeat = await anon.post(
                f"/api/v1/agents/{agent_id}/heartbeat",
                json={
                    "capabilities": [{"name": "runtime-probe"}],
                    "runtime_version": "9.9.9",
                },
                headers={"X-Agent-Token": token},
            )
            assert heartbeat.status_code == 200, heartbeat.text
            assert heartbeat.json()["status"] == "ok"

            bad_heartbeat = await anon.post(
                f"/api/v1/agents/{agent_id}/heartbeat",
                json={},
                headers={"X-Agent-Token": "nope"},
            )
            assert bad_heartbeat.status_code == 401, bad_heartbeat.text

            # 管理员心跳（浏览器会话）不允许代 Agent 续命
            async with _make_client() as admin:
                await _login(admin, "admin", "Admin@12345")
                admin_hb = await admin.post(
                    f"/api/v1/agents/{agent_id}/heartbeat", json={}
                )
                assert admin_hb.status_code == 403, admin_hb.text

                # 未上报端点时不能审批；该实例已上报端点，审批成功
                approved = await admin.post(f"/api/v1/agents/{agent_id}/approve")
                assert approved.status_code == 200, approved.text
                assert approved.json()["status"] == "online"

                detail = await admin.get(f"/api/v1/agents/{agent_id}")
                assert detail.status_code == 200, detail.text
        finally:
            from app.models.agent import Agent

            await _cleanup(Agent, Agent.id == agent_id)


@pytest.mark.asyncio
async def test_agents_self_registration_internal_only(monkeypatch):
    from app.api.v1 import agents as agents_api
    from app.config import settings

    monkeypatch.setattr(settings, "agent_token", "cov-shared-token")
    monkeypatch.setattr(agents_api, "_request_is_internal", lambda request: False)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post(
            "/api/v1/agents",
            json={"name": _u("Self"), "type": "code"},
            headers={"X-Agent-Token": "cov-shared-token"},
        )
        assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_agents_heartbeat_capabilities_and_paused():
    from app.schemas.agent import encrypt_api_key

    enc, _ = encrypt_api_key("dedicated-token")
    agent = await _make_agent(
        status="offline", endpoint="http://127.0.0.1:19021", auth_token_enc=enc
    )
    headers = {"X-Agent-Token": "dedicated-token"}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
            first = await anon.post(
                f"/api/v1/agents/{agent.id}/heartbeat",
                json={
                    "capabilities": [{"name": "a"}],
                    "runtime_version": "1.2.3",
                    "desired_status": "paused",
                },
                headers=headers,
            )
            assert first.status_code == 200, first.text

            second = await anon.post(
                f"/api/v1/agents/{agent.id}/heartbeat",
                json={"capabilities": [{"name": "a"}, {"name": "b"}], "desired_status": "paused"},
                headers=headers,
            )
            assert second.status_code == 200, second.text

            # 非法 JSON 请求体走 swallowed 分支，仍返回 ok
            broken = await anon.post(
                f"/api/v1/agents/{agent.id}/heartbeat",
                content=b"not-json",
                headers={**headers, "Content-Type": "application/json"},
            )
            assert broken.status_code == 200, broken.text

        async with _make_client() as admin:
            await _login(admin, "admin", "Admin@12345")
            detail = await admin.get(f"/api/v1/agents/{agent.id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["status"] == "paused"
    finally:
        from app.models.agent import Agent

        await _cleanup(Agent, Agent.id == agent.id)


@pytest.mark.asyncio
async def test_agents_user_private_agent_and_scope(demo_client, admin_client):
    from app.models.agent import Agent

    global_agent = await _make_agent(name=_u("GlobalAgent"), owner_id=None)
    name = _u("MyAgent")
    created = await demo_client.post(
        "/api/v1/agents/mine",
        json={
            "name": name,
            "type": "code",
            "description": "私有",
            "model": "gpt-4o-mini",
            "api_key": "sk-private-1234",
            "base_url": "http://127.0.0.1:11434",
        },
    )
    assert created.status_code == 201, created.text
    mine_id = created.json()["id"]

    try:
        duplicate = await demo_client.post(
            "/api/v1/agents/mine", json={"name": name, "type": "code"}
        )
        assert duplicate.status_code == 400, duplicate.text

        blank = await demo_client.post(
            "/api/v1/agents/mine", json={"name": "   ", "type": "code"}
        )
        assert blank.status_code == 400, blank.text

        bad_base = await demo_client.post(
            "/api/v1/agents/mine",
            json={"name": _u("My"), "type": "code", "base_url": "ftp://x"},
        )
        assert bad_base.status_code == 400, bad_base.text

        own = await demo_client.get(f"/api/v1/agents/{mine_id}")
        assert own.status_code == 200, own.text

        foreign = await demo_client.get(f"/api/v1/agents/{global_agent.id}")
        assert foreign.status_code == 404, foreign.text

        update_foreign = await demo_client.put(
            f"/api/v1/agents/{global_agent.id}", json={"name": "hijack"}
        )
        assert update_foreign.status_code == 404, update_foreign.text

        delete_foreign = await demo_client.delete(f"/api/v1/agents/{global_agent.id}")
        assert delete_foreign.status_code == 404, delete_foreign.text

        renamed = await demo_client.put(
            f"/api/v1/agents/{mine_id}", json={"name": name + "-2"}
        )
        assert renamed.status_code == 200, renamed.text

        deleted = await demo_client.delete(f"/api/v1/agents/{mine_id}")
        assert deleted.status_code == 200, deleted.text
    finally:
        await _cleanup(Agent, Agent.id.in_([mine_id, global_agent.id]))


@pytest.mark.asyncio
async def test_agents_delete_busy_and_cascade(admin_client):
    from app.models.agent import Agent
    from app.models.group import AgentGroup, GroupMember
    from app.models.message import Message
    from app.models.task import SubTask

    agent = await _make_agent(name=_u("BusyAgent"), owner_id=None)
    task = await _make_task(owner_id=None)
    subtask = await _make_subtask(task.id, agent_id=agent.id, status="running")
    group_id = f"grp-{task.id}"
    try:
        busy = await admin_client.delete(f"/api/v1/agents/{agent.id}")
        assert busy.status_code == 409, busy.text

        async with async_session() as db:
            await db.execute(
                SubTask.__table__.update().where(SubTask.id == subtask.id).values(status="completed")
            )
            db.add(AgentGroup(id=group_id, task_id=task.id, status="closed"))
            db.add(GroupMember(group_id=group_id, agent_id=agent.id))
            db.add(
                Message(
                    msg_id=uuid.uuid4().hex,
                    session_id=task.id,
                    sender_id=agent.id,
                    receiver_id="*",
                    performative="INFORM",
                    content={},
                )
            )
            await db.commit()

        deleted = await admin_client.delete(f"/api/v1/agents/{agent.id}")
        assert deleted.status_code == 200, deleted.text

        async with async_session() as db:
            left = (
                await db.execute(select(SubTask).where(SubTask.id == subtask.id))
            ).scalar_one()
            assert left.agent_id is None
            members = (
                await db.execute(select(GroupMember).where(GroupMember.group_id == group_id))
            ).scalars().all()
            assert members == []
    finally:
        await _cleanup(Message, Message.session_id == task.id)
        await _cleanup(GroupMember, GroupMember.group_id == group_id)
        await _cleanup(AgentGroup, AgentGroup.id == group_id)
        await _cleanup(SubTask, SubTask.task_id == task.id)
        from app.models.task import Task

        await _cleanup(Task, Task.id == task.id)
        await _cleanup(Agent, Agent.id == agent.id)


@pytest.mark.asyncio
async def test_agents_list_without_uid_returns_empty():
    from app.api.v1.agents import list_agents

    request = SimpleNamespace(state=SimpleNamespace(user={"role": "user", "id": None}))
    async with async_session() as db:
        result = await list_agents(request, db, page=1, page_size=10)
    assert result == []


# ─── projects.py ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_projects_upload_single_and_crud(demo_client):
    from app.api.v1 import projects as projects_api

    upload = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("src/app.py", b"print('hello')\n", "text/x-python")},
        data={"name": "单文件项目", "description": "demo"},
    )
    assert upload.status_code == 201, upload.text
    project = upload.json()
    pid = project["id"]
    assert project["file_count"] == 1
    assert project["files"][0]["path"] == "src/app.py"

    listed = await demo_client.get("/api/v1/projects")
    assert listed.status_code == 200, listed.text
    assert any(p["id"] == pid for p in listed.json())

    got = await demo_client.get(f"/api/v1/projects/{pid}")
    assert got.status_code == 200, got.text

    tree = await demo_client.get(f"/api/v1/projects/{pid}/tree")
    assert tree.status_code == 200, tree.text
    assert tree.json()["tree"][0]["name"] == "src"

    read = await demo_client.get(f"/api/v1/projects/{pid}/files/src/app.py")
    assert read.status_code == 200, read.text
    assert "hello" in read.json()["content"]

    download = await demo_client.get(f"/api/v1/projects/{pid}/download/src/app.py")
    assert download.status_code == 200, download.text
    assert b"hello" in download.content

    write = await demo_client.put(
        f"/api/v1/projects/{pid}/files/src/app.py",
        json={"content": "print('changed')\n"},
    )
    assert write.status_code == 200, write.text

    new_file = await demo_client.put(
        f"/api/v1/projects/{pid}/files/docs/readme.md", json={"content": "# hi"}
    )
    assert new_file.status_code == 200, new_file.text

    tree2 = await demo_client.get(f"/api/v1/projects/{pid}/tree")
    assert tree2.status_code == 200, tree2.text

    renamed = await demo_client.put(
        f"/api/v1/projects/{pid}/name", json={"name": "改名后"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "改名后"

    # 写入保留目录 / 非法扩展名 / 超大内容
    protected = await demo_client.put(
        f"/api/v1/projects/{pid}/files/node_modules/tsc.js", json={"content": "x"}
    )
    assert protected.status_code == 403, protected.text

    bad_ext = await demo_client.put(
        f"/api/v1/projects/{pid}/files/run.sh", json={"content": "x"}
    )
    assert bad_ext.status_code == 400, bad_ext.text

    old_limit = projects_api.MAX_UPLOAD_BYTES
    projects_api.MAX_UPLOAD_BYTES = 4
    try:
        too_big = await demo_client.put(
            f"/api/v1/projects/{pid}/files/src/app.py", json={"content": "12345"}
        )
        assert too_big.status_code == 413, too_big.text
    finally:
        projects_api.MAX_UPLOAD_BYTES = old_limit

    missing_file = await demo_client.get(f"/api/v1/projects/{pid}/files/none.py")
    assert missing_file.status_code == 404, missing_file.text

    deleted = await demo_client.delete(f"/api/v1/projects/{pid}")
    assert deleted.status_code == 200, deleted.text

    gone = await demo_client.get(f"/api/v1/projects/{pid}")
    assert gone.status_code == 404, gone.text


@pytest.mark.asyncio
async def test_projects_upload_multi_zip_and_errors(demo_client):
    multi = await demo_client.post(
        "/api/v1/projects/upload",
        files=[
            ("files", ("a.py", b"a=1\n", "text/plain")),
            ("files", ("pkg/b.txt", b"b\n", "text/plain")),
        ],
        data={"name": "多文件项目"},
    )
    assert multi.status_code == 201, multi.text
    assert multi.json()["file_count"] == 2
    multi_id = multi.json()["id"]

    zip_payload = _zip_bytes([("main.py", b"print(1)\n"), ("sub/x.txt", b"x")])
    zipped = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("bundle.zip", zip_payload, "application/zip")},
    )
    assert zipped.status_code == 201, zipped.text
    assert zipped.json()["file_count"] == 2
    zip_id = zipped.json()["id"]

    bad_zip = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("bad.zip", b"not-a-zip", "application/zip")},
    )
    assert bad_zip.status_code == 400, bad_zip.text

    no_file = await demo_client.post("/api/v1/projects/upload")
    assert no_file.status_code == 400, no_file.text

    bad_ext = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("evil.sh", b"rm -rf /", "text/plain")},
    )
    assert bad_ext.status_code == 400, bad_ext.text

    dangerous_zip = _zip_bytes([("node_modules/tsc.js", b"evil")])
    with_protected = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("danger.zip", dangerous_zip, "application/zip")},
    )
    assert with_protected.status_code == 400, with_protected.text

    for pid in (multi_id, zip_id):
        resp = await demo_client.delete(f"/api/v1/projects/{pid}")
        assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_projects_helpers_direct(tmp_path):
    from fastapi import HTTPException

    from app.api.v1 import projects as projects_api

    with pytest.raises(HTTPException) as exc:
        projects_api._reject_if_too_large(projects_api.MAX_UPLOAD_BYTES + 1)
    assert exc.value.status_code == 413

    class _FakeUpload:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        async def read(self, size=-1):
            return self._chunks.pop(0) if self._chunks else b""

    with pytest.raises(HTTPException) as exc2:
        await projects_api._read_upload_capped(_FakeUpload([b"123", b"456"]), 4)
    assert exc2.value.status_code == 413

    assert await projects_api._read_upload_capped(_FakeUpload([b"ab", b""]), 10) == b"ab"

    with pytest.raises(HTTPException) as exc3:
        projects_api._safe_project_path(tmp_path, "../escape.py")
    assert exc3.value.status_code == 403

    with pytest.raises(HTTPException) as exc4:
        projects_api._check_archive_member("evil.exe")
    assert exc4.value.status_code == 400

    projects_api._check_archive_member(".env")
    with pytest.raises(HTTPException):
        projects_api._check_archive_member("noext")
    with pytest.raises(HTTPException):
        projects_api._check_writable_path("node_modules/x.js")
    with pytest.raises(HTTPException):
        projects_api._check_writable_path("x.sh")
    projects_api._check_writable_path("src/app.py")

    assert projects_api._dict_field({"a": 1}) == {"a": 1}
    assert projects_api._dict_field("text") == {"message": "text"}
    assert projects_api._dict_field(None) == {}
    assert projects_api._dict_field("") == {}

    from pathlib import Path

    assert projects_api._is_binary_path(Path("a.png")) is True
    assert projects_api._is_binary_path(Path("a.py")) is False


@pytest.mark.asyncio
async def test_projects_extract_zip_edges(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import projects as projects_api

    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    dup_zip = tmp_path / "dup.zip"
    dup_zip.write_bytes(_zip_bytes([("a.py", b"1"), ("a.py", b"2")]))
    with pytest.raises(HTTPException) as exc:
        projects_api._extract_zip_to_dir(dup_zip, project_dir)
    assert exc.value.status_code == 400

    traversal_zip = tmp_path / "trav.zip"
    traversal_zip.write_bytes(_zip_bytes([("../evil.py", b"x")]))
    infos = projects_api._extract_zip_to_dir(traversal_zip, project_dir)
    assert infos == []

    monkeypatch.setattr(projects_api, "MAX_ARCHIVE_ENTRIES", 0)
    many_zip = tmp_path / "many.zip"
    many_zip.write_bytes(_zip_bytes([("a.py", b"1")]))
    with pytest.raises(HTTPException) as exc2:
        projects_api._extract_zip_to_dir(many_zip, project_dir)
    assert exc2.value.status_code == 400

    monkeypatch.setattr(projects_api, "MAX_ARCHIVE_ENTRIES", 2000)
    monkeypatch.setattr(projects_api, "MAX_SINGLE_EXTRACT_BYTES", 1)
    big_zip = tmp_path / "big.zip"
    big_zip.write_bytes(_zip_bytes([("a.py", b"12345")]))
    with pytest.raises(HTTPException) as exc3:
        projects_api._extract_zip_to_dir(big_zip, project_dir)
    assert exc3.value.status_code == 413

    monkeypatch.setattr(projects_api, "MAX_SINGLE_EXTRACT_BYTES", 50 * 1024 * 1024)
    monkeypatch.setattr(projects_api, "MAX_EXTRACT_BYTES", 1)
    with pytest.raises(HTTPException) as exc4:
        projects_api._extract_zip_to_dir(big_zip, project_dir)
    assert exc4.value.status_code == 413


@pytest.mark.asyncio
async def test_projects_files_binary_preview_and_missing(
    demo_client, seed_users, monkeypatch
):
    from app.api.v1 import projects as projects_api
    from app.models.project import Project

    _admin, normal = seed_users
    project = await _make_project(owner_id=normal.id)

    pdir = projects_api.PROJECTS_DIR / project.id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (pdir / "weird.txt").write_bytes(b"\xff\xfe\x00bad")
    try:
        binary = await demo_client.get(f"/api/v1/projects/{project.id}/files/logo.png")
        assert binary.status_code == 200, binary.text
        assert binary.json()["binary"] is True

        undecodable = await demo_client.get(f"/api/v1/projects/{project.id}/files/weird.txt")
        assert undecodable.status_code == 200, undecodable.text
        assert undecodable.json()["binary"] is True

        download = await demo_client.get(
            f"/api/v1/projects/{project.id}/download/logo.png"
        )
        assert download.status_code == 200, download.text

        missing_download = await demo_client.get(
            f"/api/v1/projects/{project.id}/download/none.png"
        )
        assert missing_download.status_code == 404, missing_download.text

        # 已带验证结论的项目被手改 → 标记结论过期
        async with async_session() as db:
            row = (await db.execute(select(Project).where(Project.id == project.id))).scalar_one()
            row.verify = {"ok": True}
            await db.commit()
        written = await demo_client.put(
            f"/api/v1/projects/{project.id}/files/note.txt", json={"content": "hi"}
        )
        assert written.status_code == 200, written.text
        after_write = await demo_client.get(f"/api/v1/projects/{project.id}")
        assert after_write.json()["status_detail"].get("verify_stale") is True

        # 在线写入配额超限 → 413
        from app.services import storage_quota

        async def _quota_boom(*args, **kwargs):
            raise storage_quota.StorageQuotaExceeded(10, 5, 20)

        monkeypatch.setattr(storage_quota, "assert_within_quota", _quota_boom)
        quota_write = await demo_client.put(
            f"/api/v1/projects/{project.id}/files/note.txt", json={"content": "more"}
        )
        assert quota_write.status_code == 413, quota_write.text
        monkeypatch.undo()

        monkeypatch.setattr(projects_api, "MAX_TEXT_PREVIEW_BYTES", 1)
        await demo_client.get(
            f"/api/v1/projects/{project.id}/files/weird.txt"
        )
        # 二进制分支在大小判断之前，因此先命中 binary；用 txt 文本文件验证 413
        (pdir / "note.txt").write_text("hello world", encoding="utf-8")
        too_large2 = await demo_client.get(
            f"/api/v1/projects/{project.id}/files/note.txt"
        )
        assert too_large2.status_code == 413, too_large2.text
    finally:
        await _cleanup(Project, Project.id == project.id)
        import shutil

        shutil.rmtree(pdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_projects_not_found_and_access(demo_client, admin_client):
    from app.models.project import Project

    admin_project = await _make_project(owner_id="some-other-owner")
    try:
        denied = await demo_client.get(f"/api/v1/projects/{admin_project.id}")
        assert denied.status_code == 404, denied.text

        unknown = await demo_client.get(f"/api/v1/projects/{_u('none')}")
        assert unknown.status_code == 404, unknown.text

        unknown_delete = await demo_client.delete(f"/api/v1/projects/{_u('none')}")
        assert unknown_delete.status_code == 404, unknown_delete.text

        empty_tree = await admin_client.get(f"/api/v1/projects/{admin_project.id}/tree")
        assert empty_tree.status_code == 200, empty_tree.text
        assert empty_tree.json() == {"tree": []}
    finally:
        await _cleanup(Project, Project.id == admin_project.id)


@pytest.mark.asyncio
async def test_projects_acl_transfer_and_revoke(demo_client, admin_client, seed_users):
    admin, _normal = seed_users
    from app.models.project import Project

    project = await _make_project(owner_id=admin.id)
    try:
        # 普通用户无授权时不可见
        assert (await demo_client.get(f"/api/v1/projects/{project.id}")).status_code == 404

        # grantee_id 为空 / 用户不存在 / 角色未知 / 时间格式错误
        empty_grantee = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": " ", "perm": "read"},
        )
        assert empty_grantee.status_code == 400, empty_grantee.text

        missing_user = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": _u("nouser"), "perm": "read"},
        )
        assert missing_user.status_code == 400, missing_user.text

        unknown_role = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "role", "grantee_id": _u("norole"), "perm": "read"},
        )
        assert unknown_role.status_code == 400, unknown_role.text

        bad_expires = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={
                "grantee_type": "user",
                "grantee_id": admin.id,
                "perm": "read",
                "expires_at": "not-a-date",
            },
        )
        assert bad_expires.status_code == 400, bad_expires.text

        granted = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": admin.id, "perm": "manage"},
        )
        assert granted.status_code == 200, granted.text
        acl_id = granted.json()["id"]

        role_grant = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "role", "grantee_id": "user", "perm": "read"},
        )
        assert role_grant.status_code == 200, role_grant.text

        listed = await admin_client.get(f"/api/v1/projects/{project.id}/acl")
        assert listed.status_code == 200, listed.text
        assert len(listed.json()["items"]) >= 2

        revoke_missing = await admin_client.delete(
            f"/api/v1/projects/{project.id}/acl/{_u('none')}"
        )
        assert revoke_missing.status_code == 404, revoke_missing.text

        revoked = await admin_client.delete(
            f"/api/v1/projects/{project.id}/acl/{acl_id}"
        )
        assert revoked.status_code == 200, revoked.text

        # 授权 demo_user 一个 manage，让其能读 ACL 但不能修改
        grant_demo = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": _normal.id, "perm": "manage"},
        )
        assert grant_demo.status_code == 200, grant_demo.text
        demo_acl_id = grant_demo.json()["id"]

        demo_list = await demo_client.get(f"/api/v1/projects/{project.id}/acl")
        assert demo_list.status_code == 200, demo_list.text

        demo_grant = await demo_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": admin.id, "perm": "read"},
        )
        assert demo_grant.status_code == 403, demo_grant.text

        demo_revoke = await demo_client.delete(
            f"/api/v1/projects/{project.id}/acl/{demo_acl_id}"
        )
        assert demo_revoke.status_code == 403, demo_revoke.text

        # 持 manage 但不是 owner：不能转交
        demo_transfer_denied = await demo_client.post(
            f"/api/v1/projects/{project.id}/transfer",
            json={"new_owner_id": admin.id},
        )
        assert demo_transfer_denied.status_code == 403, demo_transfer_denied.text

        # 收回 manage、改授 read 后连 ACL 列表都不能看
        await admin_client.delete(f"/api/v1/projects/{project.id}/acl/{demo_acl_id}")
        read_grant = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": _normal.id, "perm": "read"},
        )
        assert read_grant.status_code == 200, read_grant.text
        demo_list_read = await demo_client.get(f"/api/v1/projects/{project.id}/acl")
        assert demo_list_read.status_code == 403, demo_list_read.text

        # 非法 perm → ValueError → 400
        bad_perm = await admin_client.post(
            f"/api/v1/projects/{project.id}/acl",
            json={"grantee_type": "user", "grantee_id": admin.id, "perm": "bogus"},
        )
        assert bad_perm.status_code == 400, bad_perm.text

        # 转交：目标用户不存在 / 非 owner 无 manage / 成功
        missing_target = await admin_client.post(
            f"/api/v1/projects/{project.id}/transfer",
            json={"new_owner_id": _u("nouser")},
        )
        assert missing_target.status_code == 400, missing_target.text

        transferred = await admin_client.post(
            f"/api/v1/projects/{project.id}/transfer",
            json={"new_owner_id": _normal.id},
        )
        assert transferred.status_code == 200, transferred.text
        assert transferred.json()["owner_id"] == _normal.id

        # 已转交给 demo：admin 仍可 manage（管理员），demo 再转交给自己（owner）
        demo_transfer = await demo_client.post(
            f"/api/v1/projects/{project.id}/transfer",
            json={"new_owner_id": admin.id},
        )
        assert demo_transfer.status_code == 200, demo_transfer.text
    finally:
        await _cleanup(Project, Project.id == project.id)
        from app.models.permission import ProjectAcl

        await _cleanup(ProjectAcl, ProjectAcl.project_id == project.id)


@pytest.mark.asyncio
async def test_projects_transfer_with_active_task(demo_client, seed_users):
    _admin, normal = seed_users
    from app.models.project import Project

    project = await _make_project(owner_id=normal.id)
    intent = await _make_intent(normal.id, project_id=project.id)
    task = await _make_task(normal.id, intent_id=intent.id, status="pending")
    try:
        active = await demo_client.post(
            f"/api/v1/projects/{project.id}/transfer",
            json={"new_owner_id": _admin.id},
        )
        assert active.status_code == 409, active.text
    finally:
        from app.models.intent import Intent
        from app.models.task import Task

        await _cleanup(Task, Task.id == task.id)
        await _cleanup(Intent, Intent.id == intent.id)
        await _cleanup(Project, Project.id == project.id)


class _FakeVerify:
    def __init__(self, ok=True, verified=True, degraded=None, errors=None):
        self.ok = ok
        self.verified = verified
        self.degraded = degraded or []
        self.language = "python"
        self.duration_ms = 1
        self.broken_files = []
        self.stages = [SimpleNamespace(errors=errors or [])]

    def to_dict(self):
        return {"ok": self.ok, "verified": self.verified, "language": self.language}

    def summary(self):
        return "验证结果摘要"


@pytest.mark.asyncio
async def test_projects_verify_branches(demo_client, seed_users, monkeypatch):
    _admin, normal = seed_users
    from app.api.v1 import projects as projects_api
    from app.core import sandbox as sandbox_module
    from app.models.project import Project

    project = await _make_project(
        owner_id=normal.id, status_detail={"total_nodes": 2, "completed_nodes": 2}
    )
    pdir = projects_api.PROJECTS_DIR / project.id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "app.py").write_text("print(1)\n", encoding="utf-8")

    async def _fake_ok(*args, **kwargs):
        return _FakeVerify()

    try:
        monkeypatch.setattr(sandbox_module.verify, "verify_project", _fake_ok)
        resp = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "ready"

        # 编译失败 → broken
        async def _fake_broken(*args, **kwargs):
            return _FakeVerify(ok=False, verified=False, errors=["SyntaxError"])

        monkeypatch.setattr(sandbox_module.verify, "verify_project", _fake_broken)
        broken = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert broken.status_code == 200, broken.text
        assert broken.json()["status"] == "broken"

        # 没编译错误但验证降级 → unverified
        async def _fake_degraded(*args, **kwargs):
            return _FakeVerify(ok=True, verified=False, degraded=["未安装 tsc"])

        monkeypatch.setattr(sandbox_module.verify, "verify_project", _fake_degraded)
        unverified = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert unverified.status_code == 200, unverified.text
        assert unverified.json()["status"] == "unverified"

        # 人工导入（total=0）且全验 → ready
        async with async_session() as db:
            row = (await db.execute(select(Project).where(Project.id == project.id))).scalar_one()
            row.status_detail = {"total_nodes": 0}
            await db.commit()
        monkeypatch.setattr(sandbox_module.verify, "verify_project", _fake_ok)
        imported = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert imported.status_code == 200, imported.text
        assert imported.json()["status"] == "ready"

        # 未完成节点 + 全验 → partial
        async with async_session() as db:
            row = (await db.execute(select(Project).where(Project.id == project.id))).scalar_one()
            row.status_detail = {"total_nodes": 3, "completed_nodes": 1}
            await db.commit()
        partial = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert partial.status_code == 200, partial.text
        assert partial.json()["status"] == "partial"

        # 项目目录不存在 → 404
        missing_project = await _make_project(owner_id=normal.id)
        try:
            missing_dir = await demo_client.post(
                f"/api/v1/projects/{missing_project.id}/verify"
            )
            assert missing_dir.status_code == 404, missing_dir.text
        finally:
            await _cleanup(Project, Project.id == missing_project.id)

        # 锁被占用 → 409
        async def _lock_busy(*args, **kwargs):
            return None

        monkeypatch.setattr(projects_api, "acquire_lock", _lock_busy)
        busy = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert busy.status_code == 409, busy.text
    finally:
        await _cleanup(Project, Project.id == project.id)
        import shutil

        shutil.rmtree(pdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_projects_delete_unlinks_intents(demo_client, seed_users):
    _admin, normal = seed_users
    from app.models.intent import Intent
    from app.models.project import Project

    project = await _make_project(owner_id=normal.id)
    intent = await _make_intent(normal.id, project_id=project.id)
    try:
        resp = await demo_client.delete(f"/api/v1/projects/{project.id}")
        assert resp.status_code == 200, resp.text
        async with async_session() as db:
            row = (await db.execute(select(Intent).where(Intent.id == intent.id))).scalar_one()
            assert row.project_id is None
    finally:
        await _cleanup(Intent, Intent.id == intent.id)
        await _cleanup(Project, Project.id == project.id)


# ─── agents.py 纯函数 / 校验分支 ─────────────────────────────────────


def test_agents_helper_branches(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from app.api.v1 import agents as agents_api
    from app.config import settings
    from app.models.agent import Agent
    from app.schemas.agent import encrypt_api_key

    # agents.json 读取异常与结构异常
    class _BadPath:
        def read_text(self, encoding=None):
            raise ValueError("bad json")

    monkeypatch.setattr(agents_api.Path, "read_text", lambda self, encoding=None: (_ for _ in ()).throw(ValueError("bad")))
    assert agents_api._trusted_agent_names() == set()

    monkeypatch.setattr(agents_api.Path, "read_text", lambda self, encoding=None: '{"not": "list"}')
    assert agents_api._trusted_agent_names() == set()

    monkeypatch.undo()

    for bad in ("ftp://127.0.0.1/x", "http://", "http://169.254.169.254/x", "http://224.0.0.1/x"):
        with pytest.raises(HTTPException) as exc:
            agents_api._validate_agent_endpoint(bad)
        assert exc.value.status_code == 400

    agents_api._validate_agent_endpoint("")
    agents_api._validate_agent_endpoint("http://localhost")
    agents_api._validate_agent_endpoint("http://agent-code:8001")
    monkeypatch.setattr(settings, "agent_allowed_endpoint_hosts", "agents.example.com")
    agents_api._validate_agent_endpoint("https://agents.example.com/x")

    for bad in ("http:///nohost", "http://metadata", "http://0.0.0.0:1", "http://224.0.0.1:1"):
        with pytest.raises(HTTPException):
            agents_api._validate_llm_base_url(bad)
    agents_api._validate_llm_base_url("https://api.deepseek.com")

    # 自服务令牌校验：管理员 / 无共享令牌 / 专属令牌 / 密文损坏
    admin = SimpleNamespace(state=SimpleNamespace(user={"role": "admin"}), headers={})
    assert agents_api._verify_agent_self_service(admin) is True

    anon = SimpleNamespace(state=SimpleNamespace(), headers={})
    monkeypatch.setattr(settings, "agent_token", "")
    with pytest.raises(HTTPException):
        agents_api._verify_agent_self_service(anon)

    monkeypatch.setattr(settings, "agent_token", "shared")
    enc, _ = encrypt_api_key("dedicated")
    agent = Agent(name="a", type="code", endpoint="", auth_token_enc=enc)
    ok = SimpleNamespace(state=SimpleNamespace(), headers={"X-Agent-Token": "dedicated"})
    assert agents_api._verify_agent_self_service(ok, agent) is False
    broken = Agent(name="b", type="code", endpoint="", auth_token_enc="broken")
    with pytest.raises(HTTPException):
        agents_api._verify_agent_self_service(ok, broken)

    # 内网判定组合分支
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    req = SimpleNamespace(client=SimpleNamespace(host="10.0.0.1"), headers={"x-forwarded-for": "1.1.1.1, 2.2.2.2"})
    assert agents_api._request_is_internal(req) is False
    req2 = SimpleNamespace(client=None, headers={})
    assert agents_api._request_is_internal(req2) is True


@pytest.mark.asyncio
async def test_agents_create_my_agent_not_logged_in_direct():
    from fastapi import HTTPException

    from app.api.v1.agents import MyAgentCreate, create_my_agent

    request = SimpleNamespace(state=SimpleNamespace(user={}))
    async with async_session() as db:
        with pytest.raises(HTTPException) as exc:
            await create_my_agent(MyAgentCreate(name="x"), request, db)
        assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_agents_update_exception_and_response_failure(admin_client, monkeypatch):

    from app.api.v1 import agents as agents_api
    from app.models.agent import Agent

    agent = await _make_agent(status="online")
    try:
        # 加密异常 → 兜底 500 并回滚
        def _boom(_key):
            raise RuntimeError("crypto down")

        monkeypatch.setattr(agents_api, "encrypt_api_key", _boom)
        resp = await admin_client.put(
            f"/api/v1/agents/{agent.id}", json={"api_key": "sk-x", "endpoint": "http://127.0.0.1:18031"}
        )
        assert resp.status_code == 500, resp.text
        monkeypatch.undo()

        # 响应构建失败 → 500
        def _enc_boom(value):
            raise RuntimeError("encode fail")

        monkeypatch.setattr(agents_api, "jsonable_encoder", _enc_boom)
        resp2 = await admin_client.put(f"/api/v1/agents/{agent.id}", json={"name": "ok-name"})
        assert resp2.status_code == 500, resp2.text
        monkeypatch.undo()
    finally:
        await _cleanup(Agent, Agent.id == agent.id)


@pytest.mark.asyncio
async def test_agents_approve_and_delete_not_found(demo_client, admin_client):
    from app.models.agent import Agent

    pending = await _make_agent(status="pending", endpoint="")
    try:
        # 非管理员审批 → 403
        denied = await demo_client.post(f"/api/v1/agents/{pending.id}/approve")
        assert denied.status_code == 403, denied.text

        # 无端点 → 400
        no_endpoint = await admin_client.post(f"/api/v1/agents/{pending.id}/approve")
        assert no_endpoint.status_code == 400, no_endpoint.text

        unknown = await admin_client.post(f"/api/v1/agents/{_u('none')}/approve")
        assert unknown.status_code == 404, unknown.text

        unknown_delete = await admin_client.delete(f"/api/v1/agents/{_u('none')}")
        assert unknown_delete.status_code == 404, unknown_delete.text

        unknown_hb = await admin_client.post(f"/api/v1/agents/{_u('none')}/heartbeat", json={})
        assert unknown_hb.status_code == 404, unknown_hb.text
    finally:
        await _cleanup(Agent, Agent.id == pending.id)


@pytest.mark.asyncio
async def test_agents_anonymous_upsert_existing(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "agent_token", "cov-shared")
    name = _u("UpsertAgent")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
            first = await anon.post(
                "/api/v1/agents",
                json={"name": name, "type": "code", "endpoint": "http://127.0.0.1:19031"},
                headers={"X-Agent-Token": "cov-shared"},
            )
            assert first.status_code == 201, first.text
            agent_id = first.json()["id"]
            issued = first.json()["agent_token"]

            # 同名再次注册：只更新运行态，类型/模型改动被拒绝
            second = await anon.post(
                "/api/v1/agents",
                json={
                    "name": name,
                    "type": "review",
                    "model": "other-model",
                    "endpoint": "http://127.0.0.1:19032",
                    "capabilities": [{"name": "probe", "description": "探针"}],
                    "description": "again",
                },
                headers={"X-Agent-Token": issued},
            )
            assert second.status_code == 201, second.text
            assert second.json()["id"] == agent_id
            assert second.json()["agent_token"]

            # 端点一致的分支
            third = await anon.post(
                "/api/v1/agents",
                json={"name": name, "type": "code", "endpoint": "http://127.0.0.1:19032"},
                headers={"X-Agent-Token": second.json()["agent_token"]},
            )
            assert third.status_code == 201, third.text

            # 管理员按名 upsert 已有记录（管理员分支）
            async with _make_client() as admin:
                await _login(admin, "admin", "Admin@12345")
                admin_upsert = await admin.post(
                    "/api/v1/agents",
                    json={
                        "name": name,
                        "type": "code",
                        "model": "new-model",
                        "api_format": "anthropic_messages",
                        "api_key": "sk-admin-9999",
                        "base_url": "http://127.0.0.1:11434",
                        "endpoint": "http://127.0.0.1:19033",
                        "description": "admin update",
                    },
                )
                assert admin_upsert.status_code == 201, admin_upsert.text
                assert admin_upsert.json()["api_key"] == "sk-admin-9999"
    finally:
        from app.models.agent import Agent

        await _cleanup(Agent, Agent.name == name)


# ─── websocket.py ───────────────────────────────────────────────────


def _ws_admin_token() -> str:
    return _ws_token_for("admin")


def _reset_redis_globals() -> None:
    """asyncio.run 之后清掉绑定到已关闭事件循环的连接池。"""
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


def test_websocket_reject_without_valid_token():
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/v1/ws"):
            pass

    bad = TestClient(app, cookies={"iacp_access_token": "not-a-jwt"})
    with pytest.raises(WebSocketDisconnect):
        with bad.websocket_connect("/api/v1/ws"):
            pass


def test_websocket_cookie_session_ping_and_subprotocol():
    from starlette.testclient import TestClient

    token = _ws_admin_token()
    client = TestClient(app, cookies={"iacp_access_token": token})
    with client.websocket_connect("/api/v1/ws") as sock:
        snapshot = sock.receive_json()
        assert snapshot["type"] == "snapshot"
        assert isinstance(snapshot["tasks"], list)
        sock.send_text("ping")
        assert sock.receive_json() == {"type": "pong"}

    with client.websocket_connect(
        "/api/v1/ws", subprotocols=["iacp-auth", token]
    ) as sock:
        assert sock.accepted_subprotocol == "iacp-auth"
        assert sock.receive_json()["type"] == "snapshot"


def test_websocket_cross_origin_and_slot_limit(monkeypatch):
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.api.v1 import websocket as ws

    token = _ws_admin_token()
    client = TestClient(app, cookies={"iacp_access_token": token})
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/api/v1/ws", headers={"Origin": "http://evil.example"}
        ):
            pass

    async def _no_slot(_uid):
        return None

    monkeypatch.setattr(ws, "_acquire_ws_slot", _no_slot)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/v1/ws"):
            pass


def test_websocket_forwards_pubsub_messages(monkeypatch):
    from starlette.testclient import TestClient

    from app.api.v1 import websocket as ws

    token = _ws_admin_token()

    class _FakePubSub:
        async def subscribe(self, *args, **kwargs):
            return None

        async def listen(self):
            yield {
                "type": "message",
                "channel": "task_status",
                "data": json.dumps({"task_id": "cov-task", "status": "running"}),
            }
            await asyncio.sleep(3600)

        async def unsubscribe(self):
            return None

        async def aclose(self):
            return None

    class _FakeRedis:
        def pubsub(self):
            return _FakePubSub()

    async def _fake_pubsub_redis():
        return _FakeRedis()

    monkeypatch.setattr(ws, "get_pubsub_redis", _fake_pubsub_redis)
    client = TestClient(app, cookies={"iacp_access_token": token})
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        event = sock.receive_json()
        assert event["task_id"] == "cov-task"
        assert event["_channel"] == "task_status"


@pytest.mark.asyncio
async def test_websocket_helpers(seed_users, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import websocket as ws
    from app.config import settings

    admin, normal = seed_users

    assert ws._ws_token(SimpleNamespace(headers={"sec-websocket-protocol": "iacp-auth, tok"}, cookies={})) == ("tok", True)
    assert ws._ws_token(SimpleNamespace(headers={}, cookies={"iacp_access_token": "ck"})) == ("ck", False)
    assert ws._ws_token(SimpleNamespace(headers={}, cookies={})) == ("", False)

    assert await ws._ws_user("") is None
    assert await ws._ws_user("bad-token") is None
    from app.core.jwt_utils import create_access_token, create_refresh_token

    assert await ws._ws_user(create_refresh_token(admin.id)) is None
    assert await ws._ws_user(
        create_access_token(admin.id, admin.role, admin.username or "", 999)
    ) is None
    user = await ws._ws_user(
        create_access_token(admin.id, admin.role, admin.username or "", admin.token_version or 0)
    )
    assert user and user["id"] == admin.id

    # 快照：管理员与非管理员分支
    task = await _make_task(normal.id, status="running")
    try:
        admin_snapshot = await ws._ws_snapshot({"id": admin.id, "role": "admin"})
        assert isinstance(admin_snapshot, list)

        user_snapshot = await ws._ws_snapshot({"id": normal.id, "role": "user"})
        assert any(t["task_id"] == task.id for t in user_snapshot)

        # 事件接收过滤 + 每个连接独立的缓存
        admin_cache: dict = {}
        assert await ws._may_receive({"task_id": task.id}, {"role": "admin", "id": admin.id}, admin_cache) is True
        user_cache: dict = {}
        assert await ws._may_receive({"task_id": task.id}, {"role": "user", "id": normal.id}, user_cache) is True
        denied_cache: dict = {}
        assert await ws._may_receive({"task_id": task.id}, {"role": "user", "id": admin.id}, denied_cache) is False
        assert await ws._may_receive({"task_id": task.id}, {"role": "user", "id": admin.id}, denied_cache) is False
        assert await ws._may_receive({}, {"role": "user", "id": normal.id}, denied_cache) is False
    finally:
        from app.models.task import Task

        await _cleanup(Task, Task.id == task.id)

    # 快照失败降级为空
    monkeypatch.setattr(ws, "async_session", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert await ws._ws_snapshot({"role": "admin"}) == []
    monkeypatch.undo()

    # 名额：关闭 / 正常占用 / 超限 / 释放 / 续期 / Redis 异常降级
    monkeypatch.setattr(settings, "ws_max_connections_per_user", 0)
    assert await ws._acquire_ws_slot("u1") == "disabled"
    await ws._release_ws_slot("u1", "disabled")
    await ws._touch_ws_slot("u1", "degraded")

    monkeypatch.setattr(settings, "ws_max_connections_per_user", 1)
    slot1 = await ws._acquire_ws_slot("cov-ws-user")
    assert slot1 and slot1 not in ("disabled", "degraded")
    assert await ws._acquire_ws_slot("cov-ws-user") is None
    await ws._touch_ws_slot("cov-ws-user", slot1)
    await ws._release_ws_slot("cov-ws-user", slot1)
    from app.core.redis_client import get_redis

    r = await get_redis()
    await r.delete("ws:conn:cov-ws-user")

    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(ws, "get_redis", _boom)
    assert await ws._acquire_ws_slot("u2") == "degraded"
    await ws._release_ws_slot("u2", "slot")
    await ws._touch_ws_slot("u2", "slot")


# ─── executions.py ──────────────────────────────────────────────────


@pytest_asyncio.fixture
async def _no_dispatch(monkeypatch):
    from app.api.v1 import executions as executions_api

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(executions_api, "dispatch_after_commit", _noop)
    monkeypatch.setattr(executions_api, "enqueue_pro_command", lambda *a, **k: None)
    yield


@pytest.mark.asyncio
async def test_executions_start_branches(demo_client, seed_users, _no_dispatch, monkeypatch):
    from app.api.v1 import executions as executions_api
    from app.models.task import Task

    _admin, normal = seed_users
    other_task = await _make_task(_admin.id, status="pending")
    running = await _make_task(normal.id, status="running")
    completed = await _make_task(normal.id, status="completed")
    pending = await _make_task(normal.id, status="pending")
    pro_task = await _make_task(normal.id, status="pending", runtime_profile="pro")
    try:
        unknown = await demo_client.post(f"/api/v1/executions/{_u('none')}/start")
        assert unknown.status_code == 404, unknown.text

        foreign = await demo_client.post(f"/api/v1/executions/{other_task.id}/start")
        assert foreign.status_code == 404, foreign.text

        already = await demo_client.post(f"/api/v1/executions/{running.id}/start")
        assert already.status_code == 409, already.text

        not_pending = await demo_client.post(f"/api/v1/executions/{completed.id}/start")
        assert not_pending.status_code == 400, not_pending.text

        started = await demo_client.post(f"/api/v1/executions/{pending.id}/start")
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "started"

        # 已变 running 后再次提交 → 409
        again = await demo_client.post(f"/api/v1/executions/{pending.id}/start")
        assert again.status_code == 409, again.text

        # Pro + 外部模式：写 Outbox 命令（已打桩）
        monkeypatch.setattr(executions_api, "is_external_mode", lambda: True)
        pro = await demo_client.post(f"/api/v1/executions/{pro_task.id}/start")
        assert pro.status_code == 200, pro.text
        assert pro.json()["runtime_profile"] == "pro"
    finally:
        await _cleanup(Task, Task.id.in_([other_task.id, running.id, completed.id, pending.id, pro_task.id]))


@pytest.mark.asyncio
async def test_executions_resume_branches(demo_client, seed_users, _no_dispatch, monkeypatch):
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import SubTask, Task

    _admin, normal = seed_users
    unknown = await _make_task(normal.id, status="failed")
    running = await _make_task(normal.id, status="running")
    pending = await _make_task(normal.id, status="pending")
    no_project = await _make_task(normal.id, status="completed")
    ready_project = await _make_project(normal.id, status="ready")
    ready_intent = await _make_intent(normal.id, project_id=ready_project.id)
    ready_task = await _make_task(normal.id, intent_id=ready_intent.id, status="completed")
    broken_no_nodes = await _make_project(normal.id, status="broken")
    broken_no_nodes_intent = await _make_intent(normal.id, project_id=broken_no_nodes.id)
    no_nodes_task = await _make_task(normal.id, intent_id=broken_no_nodes_intent.id, status="completed")

    repair_project = await _make_project(
        normal.id,
        status="broken",
        status_detail={"broken_nodes": ["n1"], "broken_files": ["a.py"]},
        verify={"stages": [{"errors": ["E1", "E2"]}]},
    )
    repair_intent = await _make_intent(normal.id, project_id=repair_project.id)
    repair_task = await _make_task(normal.id, intent_id=repair_intent.id, status="completed")

    failed_task = await _make_task(normal.id, status="failed")
    all_done_task = await _make_task(normal.id, status="failed")

    await _make_subtask(repair_task.id, node_id="n1", status="failed")
    await _make_subtask(repair_task.id, node_id="n2", status="completed")
    await _make_subtask(failed_task.id, node_id="n1", status="completed")
    await _make_subtask(failed_task.id, node_id="n2", status="pending")
    await _make_subtask(all_done_task.id, node_id="n1", status="completed")

    try:
        r = await demo_client.post(f"/api/v1/executions/{_u('none')}/resume")
        assert r.status_code == 404, r.text
        r = await demo_client.post(f"/api/v1/executions/{running.id}/resume")
        assert r.status_code == 409, r.text
        r = await demo_client.post(f"/api/v1/executions/{pending.id}/resume")
        assert r.status_code == 400, r.text
        r = await demo_client.post(f"/api/v1/executions/{no_project.id}/resume")
        assert r.status_code == 400, r.text
        r = await demo_client.post(f"/api/v1/executions/{ready_task.id}/resume")
        assert r.status_code == 400, r.text
        r = await demo_client.post(f"/api/v1/executions/{no_nodes_task.id}/resume")
        assert r.status_code == 409, r.text

        resumed = await demo_client.post(f"/api/v1/executions/{failed_task.id}/resume")
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["mode"] == "resume"
        assert resumed.json()["resumed_nodes"] == ["n2"]

        repaired = await demo_client.post(f"/api/v1/executions/{repair_task.id}/resume")
        assert repaired.status_code == 200, repaired.text
        body = repaired.json()
        assert body["mode"] == "repair_broken"
        assert body["resumed_nodes"] == ["n1"]
        assert body["kept_nodes"] == ["n2"]
        assert body["broken_files"] == ["a.py"]

        no_resume = await demo_client.post(f"/api/v1/executions/{all_done_task.id}/resume")
        assert no_resume.status_code == 409, no_resume.text
    finally:
        await _cleanup(SubTask, SubTask.task_id.in_([repair_task.id, failed_task.id, all_done_task.id]))
        await _cleanup(Task, Task.id.in_([unknown.id, running.id, pending.id, no_project.id, ready_task.id, no_nodes_task.id, repair_task.id, failed_task.id, all_done_task.id]))
        await _cleanup(Intent, Intent.id.in_([ready_intent.id, broken_no_nodes_intent.id, repair_intent.id]))
        await _cleanup(Project, Project.id.in_([ready_project.id, broken_no_nodes.id, repair_project.id]))


@pytest.mark.asyncio
async def test_executions_resume_lock_busy(demo_client, seed_users, _no_dispatch, monkeypatch):
    from app.api.v1 import executions as executions_api
    from app.models.task import Task

    _admin, normal = seed_users
    task = await _make_task(normal.id, status="failed")

    async def _lock_none(*args, **kwargs):
        return None

    monkeypatch.setattr(executions_api, "acquire_lock", _lock_none)
    try:
        resp = await demo_client.post(f"/api/v1/executions/{task.id}/resume")
        assert resp.status_code == 409, resp.text
    finally:
        await _cleanup(Task, Task.id == task.id)


@pytest.mark.asyncio
async def test_executions_cancel_branches(demo_client, seed_users, monkeypatch):
    from app.api.v1 import executions as executions_api
    from app.models.agent import Agent
    from app.models.message import Message
    from app.models.task import SubTask, Task

    _admin, normal = seed_users
    # 心跳必须新鲜：取消时只有心跳未过期的 Agent 才回 online，否则置 offline
    # （无心跳的 Agent 若被展示成在线，调度器会把新任务派给一个死实例）。
    agent = await _make_agent(
        name=_u("CancelAgent"), status="busy", endpoint="", last_heartbeat=utcnow()
    )
    task = await _make_task(normal.id, status="running")
    await _make_subtask(task.id, node_id="n1", status="pending", agent_id=agent.id)
    await _make_subtask(task.id, node_id="n2", status="running", agent_id=agent.id)
    completed = await _make_task(normal.id, status="completed")
    pro_task = await _make_task(normal.id, status="pending", runtime_profile="pro")
    try:
        unknown = await demo_client.post(f"/api/v1/executions/{_u('none')}/cancel")
        assert unknown.status_code == 404, unknown.text

        not_allowed = await demo_client.post(f"/api/v1/executions/{completed.id}/cancel")
        assert not_allowed.status_code == 400, not_allowed.text

        cancelled = await demo_client.post(f"/api/v1/executions/{task.id}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"

        async with async_session() as db:
            agent_row = await db.get(Agent, agent.id)
            assert agent_row.status == "online"
            msgs = (
                await db.execute(select(Message).where(Message.session_id == task.id))
            ).scalars().all()
            assert any(m.performative == "CANCEL" for m in msgs)

        # 心跳已过期：取消后不能"复活"为在线，应直接置 offline
        stale_agent = await _make_agent(
            name=_u("StaleAgent"),
            status="busy",
            endpoint="",
            last_heartbeat=utcnow() - timedelta(hours=1),
        )
        stale_task = await _make_task(normal.id, status="running")
        await _make_subtask(
            stale_task.id, node_id="s1", status="running", agent_id=stale_agent.id
        )
        try:
            stale_resp = await demo_client.post(f"/api/v1/executions/{stale_task.id}/cancel")
            assert stale_resp.status_code == 200, stale_resp.text
            async with async_session() as db:
                stale_row = await db.get(Agent, stale_agent.id)
                assert stale_row.status == "offline"
        finally:
            await _cleanup(Message, Message.session_id == stale_task.id)
            await _cleanup(SubTask, SubTask.task_id == stale_task.id)
            await _cleanup(Task, Task.id == stale_task.id)
            await _cleanup(Agent, Agent.id == stale_agent.id)

        # Pro 外部模式取消
        monkeypatch.setattr(executions_api, "is_external_mode", lambda: True)
        monkeypatch.setattr(executions_api, "enqueue_pro_command", lambda *a, **k: None)
        pro = await demo_client.post(f"/api/v1/executions/{pro_task.id}/cancel")
        assert pro.status_code == 200, pro.text
        assert pro.json()["runtime_profile"] == "pro"

        # 推送失败不影响取消事实
        async def _publish_boom(*args, **kwargs):
            raise RuntimeError("pubsub down")

        monkeypatch.setattr(executions_api, "publish_task_status", _publish_boom)
        pending2 = await _make_task(normal.id, status="pending")
        try:
            resp = await demo_client.post(f"/api/v1/executions/{pending2.id}/cancel")
            assert resp.status_code == 200, resp.text
        finally:
            await _cleanup(Message, Message.session_id == pending2.id)
            await _cleanup(Task, Task.id == pending2.id)

        # 远程 Agent 取消失败只告警
        from app.schemas.agent import encrypt_api_key

        enc, _ = encrypt_api_key("tok")
        remote = await _make_agent(
            name=_u("RemoteAgent"), status="busy", endpoint="http://127.0.0.1:1", auth_token_enc=enc
        )
        try:
            async with async_session() as db:
                await executions_api._cancel_remote_agents(db, task.id, {remote.id})
        finally:
            await _cleanup(Agent, Agent.id == remote.id)
    finally:
        await _cleanup(SubTask, SubTask.task_id == task.id)
        await _cleanup(Message, Message.session_id.in_([task.id, pro_task.id]))
        await _cleanup(Task, Task.id.in_([task.id, completed.id, pro_task.id]))
        await _cleanup(Agent, Agent.id == agent.id)


# ─── uploads.py ─────────────────────────────────────────────────────


async def _init_upload(client, **overrides):
    body = {
        "filename": "data.py",
        "total_size": 5,
        "total_chunks": 1,
        "chunk_size": 256 * 1024,
    }
    body.update(overrides)
    return await client.post("/api/v1/uploads/init", json=body)


@pytest.mark.asyncio
async def test_uploads_init_validation_and_abort(demo_client, admin_client, monkeypatch):
    from app.config import settings

    ok = await _init_upload(demo_client, filename="data.py")
    assert ok.status_code == 201, ok.text
    sid = ok.json()["id"]
    zip_id = ""
    completed_id = ""
    completed_project = ""
    try:
        zip_ok = await _init_upload(demo_client, filename="bundle.zip")
        assert zip_ok.status_code == 201, zip_ok.text
        zip_id = zip_ok.json()["id"]

        bad_ext = await _init_upload(demo_client, filename="evil.sh")
        assert bad_ext.status_code == 400, bad_ext.text

        monkeypatch.setattr(settings, "upload_session_max_bytes", 1)
        too_big = await _init_upload(demo_client)
        assert too_big.status_code == 413, too_big.text
        monkeypatch.undo()

        monkeypatch.setattr(settings, "upload_max_chunks", 0)
        too_many = await _init_upload(demo_client)
        assert too_many.status_code == 400, too_many.text
        monkeypatch.undo()

        tiny_chunk = await _init_upload(demo_client, chunk_size=1024)
        assert tiny_chunk.status_code == 400, tiny_chunk.text

        huge_chunk = await _init_upload(demo_client, chunk_size=settings.upload_chunk_max_bytes + 1)
        assert huge_chunk.status_code == 400, huge_chunk.text

        mismatch = await _init_upload(demo_client, total_size=5, total_chunks=2)
        assert mismatch.status_code == 400, mismatch.text

        status = await demo_client.get(f"/api/v1/uploads/{sid}")
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "uploading"

        foreign = await admin_client.get(f"/api/v1/uploads/{sid}")
        assert foreign.status_code == 404, foreign.text

        aborted = await demo_client.post(f"/api/v1/uploads/{sid}/abort")
        assert aborted.status_code == 200, aborted.text

        completed_abort = await demo_client.post(f"/api/v1/uploads/{zip_id}/abort")
        assert completed_abort.status_code == 200, completed_abort.text

        # 完成后不能放弃
        completed_body = await _init_upload(demo_client)
        completed_id = completed_body.json()["id"]
        await demo_client.put(
            f"/api/v1/uploads/{completed_id}/chunks/0", content=b"hello"
        )
        done = await demo_client.post(f"/api/v1/uploads/{completed_id}/complete")
        assert done.status_code == 200, done.text
        completed_project = done.json()["project_id"]
        refuse = await demo_client.post(f"/api/v1/uploads/{completed_id}/abort")
        assert refuse.status_code == 409, refuse.text
    finally:
        from app.models.project import Project
        from app.models.upload_session import UploadSession

        await _cleanup(UploadSession, UploadSession.id.in_([sid, zip_id, completed_id]))
        if completed_project:
            await _cleanup(Project, Project.id == completed_project)


@pytest.mark.asyncio
async def test_uploads_chunk_validation_and_complete(demo_client, seed_users):
    from app.models.project import Project
    from app.models.upload_session import UploadSession

    _admin, normal = seed_users
    chunk_size = 256 * 1024
    init = await _init_upload(
        demo_client,
        filename="file.py",
        total_size=chunk_size + 10,
        total_chunks=2,
        chunk_size=chunk_size,
    )
    assert init.status_code == 201, init.text
    sid = init.json()["id"]
    payload0 = b"a" * chunk_size
    payload1 = b"b" * 10
    digest = hashlib.sha256(payload0 + payload1).hexdigest()
    project_id = ""
    sha_id = ""

    try:
        out_of_range = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/5", content=b"x"
        )
        assert out_of_range.status_code == 400, out_of_range.text

        empty = await demo_client.put(f"/api/v1/uploads/{sid}/chunks/0", content=b"")
        assert empty.status_code == 400, empty.text

        wrong_size = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/0", content=b"short"
        )
        assert wrong_size.status_code == 400, wrong_size.text

        bad_sha = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/0",
            content=payload0,
            headers={"X-Chunk-Sha256": "0" * 64},
        )
        assert bad_sha.status_code == 400, bad_sha.text

        chunk0 = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/0", content=payload0
        )
        assert chunk0.status_code == 200, chunk0.text
        assert chunk0.json()["received_count"] == 1

        chunk1 = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/1", content=payload1
        )
        assert chunk1.status_code == 200, chunk1.text

        from app.api.v1 import uploads as uploads_api

        assert uploads_api._session_dir_size(sid) >= chunk_size

        completed = await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        assert completed.status_code == 200, completed.text
        project_id = completed.json()["project_id"]
        assert completed.json()["session"]["status"] == "completed"

        async with async_session() as db:
            project = await db.get(Project, project_id)
            assert project is not None
            assert project.owner_id == normal.id
        async with async_session() as db:
            session_row = await db.get(UploadSession, sid)
            assert session_row.status == "completed"

        # 会话已完成 → 再次 complete 409
        again = await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        assert again.status_code == 409, again.text

        # 哈希校验通过（声明了 sha256 的场景）
        sha_init = await _init_upload(demo_client, sha256=digest)
        sha_id = sha_init.json()["id"]
        await demo_client.put(f"/api/v1/uploads/{sha_id}/chunks/0", content=b"hello")
        # 声明的是两片内容的哈希，单片会话必然不匹配
        mismatch = await demo_client.post(f"/api/v1/uploads/{sha_id}/complete")
        assert mismatch.status_code == 400, mismatch.text
    finally:
        await _cleanup(UploadSession, UploadSession.id.in_([sid, sha_id]))
        if project_id:
            await _cleanup(Project, Project.id == project_id)


@pytest.mark.asyncio
async def test_uploads_complete_errors_and_virus(demo_client, monkeypatch):
    from app.core import redis_client, virus_scan
    from app.models.upload_session import UploadSession

    # 分片不完整
    init = await _init_upload(demo_client)
    sid = init.json()["id"]
    ids = [sid]
    try:
        incomplete = await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        assert incomplete.status_code == 400, incomplete.text

        # 拼装大小不一致
        size_init = await _init_upload(demo_client, total_size=5)
        size_id = size_init.json()["id"]
        ids.append(size_id)
        await demo_client.put(f"/api/v1/uploads/{size_id}/chunks/0", content=b"abcd")
        size_err = await demo_client.post(f"/api/v1/uploads/{size_id}/complete")
        assert size_err.status_code == 400, size_err.text

        # 病毒检出
        virus_init = await _init_upload(demo_client)
        virus_id = virus_init.json()["id"]
        ids.append(virus_id)
        await demo_client.put(f"/api/v1/uploads/{virus_id}/chunks/0", content=b"hello")

        async def _virus(*args, **kwargs):
            raise virus_scan.VirusFound("EICAR")

        monkeypatch.setattr(virus_scan, "scan_file", _virus)
        infected = await demo_client.post(f"/api/v1/uploads/{virus_id}/complete")
        assert infected.status_code == 400, infected.text
        monkeypatch.undo()

        # 扫描器不可用
        scan_init = await _init_upload(demo_client)
        scan_id = scan_init.json()["id"]
        ids.append(scan_id)
        await demo_client.put(f"/api/v1/uploads/{scan_id}/chunks/0", content=b"hello")

        async def _scan_down(*args, **kwargs):
            raise virus_scan.ScannerUnavailable("down")

        monkeypatch.setattr(virus_scan, "scan_file", _scan_down)
        unavailable = await demo_client.post(f"/api/v1/uploads/{scan_id}/complete")
        assert unavailable.status_code == 503, unavailable.text
        monkeypatch.undo()

        # 锁被占用
        lock_init = await _init_upload(demo_client)
        lock_id = lock_init.json()["id"]
        ids.append(lock_id)

        async def _lock_none(*args, **kwargs):
            return None

        monkeypatch.setattr(redis_client, "acquire_lock", _lock_none)
        locked = await demo_client.post(f"/api/v1/uploads/{lock_id}/complete")
        assert locked.status_code == 409, locked.text
        monkeypatch.undo()

        # 无效 zip
        zip_init = await _init_upload(demo_client, filename="bad.zip")
        zip_id = zip_init.json()["id"]
        ids.append(zip_id)
        await demo_client.put(f"/api/v1/uploads/{zip_id}/chunks/0", content=b"notzip")
        bad_zip = await demo_client.post(f"/api/v1/uploads/{zip_id}/complete")
        assert bad_zip.status_code == 400, bad_zip.text
    finally:
        await _cleanup(UploadSession, UploadSession.id.in_(ids))


@pytest.mark.asyncio
async def test_uploads_complete_quota_and_zip_success(demo_client, monkeypatch):
    from app.models.project import Project
    from app.models.upload_session import UploadSession
    from app.services import storage_quota

    zip_payload = _zip_bytes([("main.py", b"print(1)\n"), ("sub/x.txt", b"x")])
    init = await _init_upload(
        demo_client,
        filename="bundle.zip",
        total_size=len(zip_payload),
        sha256=hashlib.sha256(zip_payload).hexdigest(),
    )
    assert init.status_code == 201, init.text
    sid = init.json()["id"]

    quota_init = await _init_upload(demo_client)
    quota_id = quota_init.json()["id"]
    await demo_client.put(f"/api/v1/uploads/{quota_id}/chunks/0", content=b"hello")

    project_id = None
    try:
        await demo_client.put(f"/api/v1/uploads/{sid}/chunks/0", content=zip_payload)
        done = await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        assert done.status_code == 200, done.text
        project_id = done.json()["project_id"]
        async with async_session() as db:
            project = await db.get(Project, project_id)
            assert project.file_count == 2

        async def _quota_boom(*args, **kwargs):
            raise storage_quota.StorageQuotaExceeded(10, 5, 20)

        monkeypatch.setattr(storage_quota, "assert_within_quota", _quota_boom)
        quota = await demo_client.post(f"/api/v1/uploads/{quota_id}/complete")
        assert quota.status_code == 413, quota.text
        monkeypatch.undo()

        # 越权：管理员读取 / 上传 / 完成 / 放弃 demo 的会话
        async with _make_client() as admin:
            await _login(admin, "admin", "Admin@12345")
            for method, path in (
                ("get", f"/api/v1/uploads/{quota_id}"),
                ("put", f"/api/v1/uploads/{quota_id}/chunks/0"),
                ("post", f"/api/v1/uploads/{quota_id}/complete"),
                ("post", f"/api/v1/uploads/{quota_id}/abort"),
            ):
                resp = await getattr(admin, method)(path, content=b"x") if method == "put" else await getattr(admin, method)(path)
                assert resp.status_code == 404, (path, resp.text)
    finally:
        await _cleanup(UploadSession, UploadSession.id.in_([sid, quota_id]))
        if project_id:
            await _cleanup(Project, Project.id == project_id)


# ─── skills.py ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_skills_crud_and_permissions(demo_client, admin_client):
    from app.models.skill import SkillConfig

    name = _u("covskill")
    created = await admin_client.post(
        "/api/v1/skills",
        json={
            "name": name,
            "display_name": "覆盖率技能",
            "description": "d",
            "content": "用 @covskill 触发",
            "config": {"temperature": 0.2},
        },
    )
    assert created.status_code == 201, created.text
    skill_id = created.json()["id"]

    try:
        listed = await admin_client.get("/api/v1/skills")
        assert listed.status_code == 200, listed.text
        assert any(s["id"] == skill_id for s in listed.json())

        detail = await admin_client.get(f"/api/v1/skills/{skill_id}")
        assert detail.status_code == 200, detail.text

        missing = await admin_client.get(f"/api/v1/skills/{_u('none')}")
        assert missing.status_code == 404, missing.text

        updated = await admin_client.put(
            f"/api/v1/skills/{skill_id}",
            json={"display_name": "改名技能", "enabled": False},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["display_name"] == "改名技能"

        missing_update = await admin_client.put(
            f"/api/v1/skills/{_u('none')}", json={"display_name": "x"}
        )
        assert missing_update.status_code == 404, missing_update.text

        toggled = await admin_client.post(f"/api/v1/skills/{skill_id}/toggle")
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["enabled"] is True

        missing_toggle = await admin_client.post(f"/api/v1/skills/{_u('none')}/toggle")
        assert missing_toggle.status_code == 404, missing_toggle.text

        triggers = await demo_client.get("/api/v1/skills/triggers")
        assert triggers.status_code == 200, triggers.text

        # 普通用户无 agent:manage
        assert (await demo_client.get("/api/v1/skills")).status_code == 403
        assert (
            await demo_client.post(
                "/api/v1/skills", json={"name": _u("x"), "display_name": "x"}
            )
        ).status_code == 403
        assert (
            await demo_client.delete(f"/api/v1/skills/{skill_id}")
        ).status_code == 403

        deleted = await admin_client.delete(f"/api/v1/skills/{skill_id}")
        assert deleted.status_code == 200, deleted.text
        again = await admin_client.delete(f"/api/v1/skills/{skill_id}")
        assert again.status_code == 404, again.text
    finally:
        await _cleanup(SkillConfig, SkillConfig.id == skill_id)
        await _cleanup(SkillConfig, SkillConfig.name == name)


@pytest.mark.asyncio
async def test_skills_upload_md(admin_client):
    from app.api.v1.skills import _parse_skill_md
    from app.models.skill import SkillConfig

    name = _u("matskill")
    fm = (
        "---\n"
        f"name: {name}\n"
        "display_name: 上传技能\n"
        "description: from md\n"
        "enabled: false\n"
        "config:\n  top_k: 3\n"
        "---\n"
        "正文内容"
    )
    first = await admin_client.post(
        "/api/v1/skills/upload",
        files={"file": ("SKILL.md", fm.encode("utf-8"), "text/markdown")},
    )
    assert first.status_code == 201, first.text
    assert first.json()["name"] == name
    assert first.json()["enabled"] is False
    assert first.json()["config"] == {"top_k": 3}

    second = await admin_client.post(
        "/api/v1/skills/upload",
        files={"file": ("SKILL.md", fm.encode("utf-8"), "text/markdown")},
    )
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]

    plain = await admin_client.post(
        "/api/v1/skills/upload",
        files={"file": ("My Skill.md", b"# no frontmatter\n", "text/markdown")},
    )
    assert plain.status_code == 201, plain.text
    assert plain.json()["name"] == "my_skill"
    assert plain.json()["display_name"] == "my_skill"

    try:
        not_md = await admin_client.post(
            "/api/v1/skills/upload",
            files={"file": ("SKILL.txt", b"x", "text/plain")},
        )
        assert not_md.status_code == 400, not_md.text

        bad_encoding = await admin_client.post(
            "/api/v1/skills/upload",
            files={"file": ("bad.md", b"\xff\xfe\x00", "text/markdown")},
        )
        assert bad_encoding.status_code == 400, bad_encoding.text

        too_big = await admin_client.post(
            "/api/v1/skills/upload",
            files={"file": ("big.md", b"a" * (1024 * 1024 + 1), "text/markdown")},
        )
        assert too_big.status_code == 413, too_big.text

        assert _parse_skill_md("no frontmatter") == {"content": "no frontmatter"}
        assert _parse_skill_md("---\n[unclosed\n---\nbody") == {
            "name": "",
            "display_name": "",
            "description": "",
            "content": "body",
            "config": {},
            "enabled": True,
        }
        assert _parse_skill_md("---\n- a\n- b\n---\nbody")["name"] == ""
        weird = _parse_skill_md(
            "---\nname: 123\ndisplay_name: 9\nenabled: notbool\nconfig: [1]\n---\nbody"
        )
        assert weird["name"] == ""
        assert weird["display_name"] == ""
        assert weird["enabled"] is True
        assert weird["config"] == {}
    finally:
        await _cleanup(SkillConfig, SkillConfig.name.in_([name, "my_skill"]))


# ─── intents.py ─────────────────────────────────────────────────────


def _fake_intent_creator(calls: list):
    from app.models.intent import Intent

    async def _create(
        db,
        user_input,
        owner_id=None,
        project_id=None,
        new_project_name=None,
        request_key=None,
    ):
        calls.append(user_input)
        intent = Intent(
            user_input=user_input,
            owner_id=owner_id,
            project_id=project_id,
            request_key=request_key,
            status="parsed",
            parsed={"intent_type": "code_generation", "subtasks": []},
        )
        db.add(intent)
        await db.commit()
        await db.refresh(intent)
        return intent

    return _create


@pytest.mark.asyncio
async def test_intents_submit_and_idempotency(demo_client, seed_users, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from app.api.v1 import intents as intents_api
    from app.models.intent import Intent
    from app.models.project import Project

    _admin, normal = seed_users
    calls: list = []
    monkeypatch.setattr(intents_api, "create_intent", _fake_intent_creator(calls))

    own_project = await _make_project(normal.id)
    foreign_project = await _make_project(_admin.id)
    try:
        submitted = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "写一个登录页 @ui-ux-pro-max"},
        )
        assert submitted.status_code == 201, submitted.text
        body = submitted.json()
        assert body["skill_triggers"] == ["@ui-ux-pro-max"]
        assert body["status"] == "parsed"

        key = _u("idem")
        first = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "幂等请求"},
            headers={"Idempotency-Key": key},
        )
        assert first.status_code == 201, first.text
        second = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "幂等请求"},
            headers={"Idempotency-Key": key},
        )
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert calls.count("幂等请求") == 1

        missing_project = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "x", "project_id": _u("none")},
        )
        assert missing_project.status_code == 404, missing_project.text

        foreign = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "x", "project_id": foreign_project.id},
        )
        assert foreign.status_code == 404, foreign.text

        with_project = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "挂到项目", "project_id": own_project.id},
        )
        assert with_project.status_code == 201, with_project.text
        assert with_project.json()["project_id"] == own_project.id

        # 并发冲突且能按幂等键找回原记录
        async def _insert_then_conflict(db, user_input, owner_id=None, request_key=None, **kwargs):
            db.add(
                Intent(
                    user_input=user_input,
                    owner_id=owner_id,
                    request_key=request_key,
                    status="parsing",
                    parsed={},
                )
            )
            await db.commit()
            raise IntegrityError("INSERT", {}, Exception("dup"))

        monkeypatch.setattr(intents_api, "create_intent", _insert_then_conflict)
        conflict_key = _u("race")
        recovered = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "并发"},
            headers={"Idempotency-Key": conflict_key},
        )
        assert recovered.status_code == 201, recovered.text
        assert recovered.json()["status"] == "parsing"

        async def _conflict_no_prev(db, user_input, **kwargs):
            raise IntegrityError("INSERT", {}, Exception("dup"))

        monkeypatch.setattr(intents_api, "create_intent", _conflict_no_prev)
        conflict = await demo_client.post(
            "/api/v1/intents",
            json={"user_input": "无幂等键"},
            headers={"Idempotency-Key": _u("none")},
        )
        assert conflict.status_code == 409, conflict.text
    finally:
        # 其他用例可能遗留指向这些 intent 的任务，先断依赖再删，避免 FK 冲突
        from app.models.group import AgentGroup, GroupMember
        from app.models.message import Message
        from app.models.task import SubTask, Task

        async with async_session() as db:
            intent_ids = (
                await db.execute(select(Intent.id).where(Intent.owner_id == normal.id))
            ).scalars().all()
            if intent_ids:
                task_ids = (
                    await db.execute(select(Task.id).where(Task.intent_id.in_(intent_ids)))
                ).scalars().all()
                if task_ids:
                    group_ids = (
                        await db.execute(
                            select(AgentGroup.id).where(AgentGroup.task_id.in_(task_ids))
                        )
                    ).scalars().all()
                    if group_ids:
                        await db.execute(
                            delete(GroupMember).where(GroupMember.group_id.in_(group_ids))
                        )
                        await db.execute(
                            delete(Message).where(Message.group_id.in_(group_ids))
                        )
                        await db.execute(
                            delete(AgentGroup).where(AgentGroup.id.in_(group_ids))
                        )
                    await db.execute(delete(SubTask).where(SubTask.task_id.in_(task_ids)))
                    await db.execute(delete(Task).where(Task.id.in_(task_ids)))
            await db.execute(delete(Intent).where(Intent.owner_id == normal.id))
            await db.commit()
        await _cleanup(Project, Project.id.in_([own_project.id, foreign_project.id]))


@pytest.mark.asyncio
async def test_intents_list_get_delete(demo_client, admin_client, seed_users):
    from app.models.group import AgentGroup, GroupMember
    from app.models.intent import Intent
    from app.models.message import Message
    from app.models.task import SubTask, Task

    admin, normal = seed_users
    own = await _make_intent(normal.id)
    foreign = await _make_intent(admin.id)
    cascade = await _make_intent(normal.id, user_input="待级联删除")
    running_intent = await _make_intent(normal.id, user_input="运行中")
    running_task = await _make_task(normal.id, intent_id=running_intent.id, status="running")
    task = await _make_task(normal.id, intent_id=cascade.id, status="completed")
    await _make_subtask(task.id, node_id="n1", status="completed")
    group_id = f"grp-{task.id}"
    agent = await _make_agent(name=_u("MsgAgent"))
    try:
        listed = await demo_client.get("/api/v1/intents")
        assert listed.status_code == 200, listed.text
        ids = [i["id"] for i in listed.json()]
        assert own.id in ids and foreign.id not in ids

        admin_list = await admin_client.get("/api/v1/intents")
        assert admin_list.status_code == 200, admin_list.text

        bad_page = await demo_client.get("/api/v1/intents", params={"page": 0})
        assert bad_page.status_code == 422, bad_page.text

        got = await demo_client.get(f"/api/v1/intents/{own.id}")
        assert got.status_code == 200, got.text

        denied = await demo_client.get(f"/api/v1/intents/{foreign.id}")
        assert denied.status_code == 404, denied.text

        unknown = await demo_client.get(f"/api/v1/intents/{_u('none')}")
        assert unknown.status_code == 404, unknown.text

        running = await demo_client.delete(f"/api/v1/intents/{running_intent.id}")
        assert running.status_code == 409, running.text

        async with async_session() as db:
            db.add(AgentGroup(id=group_id, task_id=task.id, status="closed"))
            db.add(GroupMember(group_id=group_id, agent_id=agent.id))
            db.add(
                Message(
                    msg_id=uuid.uuid4().hex,
                    session_id=task.id,
                    sender_id=agent.id,
                    receiver_id="*",
                    performative="INFORM",
                    content={},
                )
            )
            db.add(
                Message(
                    msg_id=uuid.uuid4().hex,
                    session_id=cascade.id,
                    sender_id="orchestrator-01",
                    receiver_id="*",
                    performative="INFORM",
                    content={},
                )
            )
            await db.commit()

        deleted = await demo_client.delete(f"/api/v1/intents/{cascade.id}")
        assert deleted.status_code == 200, deleted.text

        async with async_session() as db:
            assert await db.get(Intent, cascade.id) is None
            assert await db.get(Task, task.id) is None
            left_msgs = (
                await db.execute(select(Message).where(Message.session_id == cascade.id))
            ).scalars().all()
            assert left_msgs == []

        foreign_delete = await demo_client.delete(f"/api/v1/intents/{foreign.id}")
        assert foreign_delete.status_code == 404, foreign_delete.text

        unknown_delete = await demo_client.delete(f"/api/v1/intents/{_u('none')}")
        assert unknown_delete.status_code == 404, unknown_delete.text
    finally:
        await _cleanup(Message, Message.session_id.in_([task.id, cascade.id]))
        await _cleanup(GroupMember, GroupMember.group_id == group_id)
        await _cleanup(AgentGroup, AgentGroup.id == group_id)
        await _cleanup(SubTask, SubTask.task_id == task.id)
        await _cleanup(Task, Task.id.in_([task.id, running_task.id]))
        await _cleanup(Intent, Intent.id.in_([own.id, foreign.id, cascade.id, running_intent.id]))
        await _cleanup(agent.__class__, agent.__class__.id == agent.id)


# ─── knowledge.py ───────────────────────────────────────────────────


async def _make_article(owner_id: str | None, title: str | None = None):
    from app.models.knowledge import KnowledgeArticle

    async with async_session() as db:
        article = KnowledgeArticle(
            title=title or _u("article"),
            summary="s",
            content="c",
            tags=["t"],
            domain="d",
            evidence_ids=[],
            concept_ids=[],
            source_count=1,
            owner_id=owner_id,
        )
        db.add(article)
        await db.commit()
        await db.refresh(article)
        return article


@pytest.mark.asyncio
async def test_knowledge_graph_endpoints(demo_client, admin_client):
    concept = await demo_client.get(
        f"/api/v1/knowledge/graph/concepts/{_u('c')}", params={"depth": 2}
    )
    assert concept.status_code == 200, concept.text
    assert concept.json()["enabled"] is False

    related = await demo_client.get(
        "/api/v1/knowledge/graph/related",
        params={"concept_a": "a", "concept_b": "b"},
    )
    assert related.status_code == 200, related.text
    assert related.json()["enabled"] is False

    project = await demo_client.get(f"/api/v1/knowledge/graph/projects/{_u('p')}")
    assert project.status_code == 200, project.text

    task = await demo_client.get(f"/api/v1/knowledge/graph/tasks/{_u('t')}")
    assert task.status_code == 200, task.text

    impact = await demo_client.get(
        "/api/v1/knowledge/graph/files/impact", params={"path": "a.py"}
    )
    assert impact.status_code == 200, impact.text

    denied = await demo_client.post("/api/v1/knowledge/graph/rebuild")
    assert denied.status_code == 403, denied.text

    rebuilt = await admin_client.post("/api/v1/knowledge/graph/rebuild")
    assert rebuilt.status_code == 200, rebuilt.text


@pytest.mark.asyncio
async def test_knowledge_rag_endpoints(demo_client, admin_client, seed_users, monkeypatch):
    from app.api.v1 import knowledge as knowledge_api
    from app.core import knowledge_base
    from app.models.knowledge import KnowledgeArticle

    admin, normal = seed_users
    own_article = await _make_article(normal.id)
    global_article = await _make_article(admin.id)
    concept_name = None

    monkeypatch.setattr(knowledge_api, "get_knowledge_stats", lambda owner=None: {"total": 1})
    monkeypatch.setattr(
        knowledge_api, "list_documents", lambda offset, limit, owner=None: {"total": 0, "items": []}
    )

    async def _search(q, top_k=5, agent_type_filter=None, owner_id=None):
        return [{"id": "d1", "score": 0.9}]

    monkeypatch.setattr(knowledge_api, "search_knowledge", _search)
    monkeypatch.setattr(knowledge_api, "clear_knowledge_base", lambda: 3)

    try:
        stats = await demo_client.get("/api/v1/knowledge/stats")
        assert stats.status_code == 200, stats.text
        assert stats.json() == {"total": 1}

        docs = await demo_client.get("/api/v1/knowledge/documents", params={"offset": 0, "limit": 5})
        assert docs.status_code == 200, docs.text

        search = await demo_client.get(
            "/api/v1/knowledge/search", params={"q": "登录", "top_k": 3, "agent_type": "code"}
        )
        assert search.status_code == 200, search.text
        assert search.json()["total"] == 1

        denied_clear = await demo_client.post("/api/v1/knowledge/clear")
        assert denied_clear.status_code == 403, denied_clear.text

        cleared = await admin_client.post("/api/v1/knowledge/clear")
        assert cleared.status_code == 200, cleared.text
        assert cleared.json() == {"deleted": 3}

        # organize：成功 + 失败降级
        async def _organize(db, top_n=10, owner_id=None):
            return [own_article]

        monkeypatch.setattr(knowledge_base, "organize_pending", _organize)
        organized = await demo_client.post("/api/v1/knowledge/organize", json={"top_n": 2})
        assert organized.status_code == 200, organized.text
        assert organized.json()["created"] == 1

        async def _organize_boom(*args, **kwargs):
            raise RuntimeError("llm down")

        monkeypatch.setattr(knowledge_base, "organize_pending", _organize_boom)
        failed = await demo_client.post("/api/v1/knowledge/organize", json={"top_n": 2})
        assert failed.status_code == 400, failed.text

        # 知识条目 CRUD
        listed = await demo_client.get("/api/v1/knowledge/articles")
        assert listed.status_code == 200, listed.text
        ids = [a["id"] for a in listed.json()["items"]]
        assert own_article.id in ids and global_article.id not in ids

        own_get = await demo_client.get(f"/api/v1/knowledge/articles/{own_article.id}")
        assert own_get.status_code == 200, own_get.text

        foreign_get = await demo_client.get(
            f"/api/v1/knowledge/articles/{global_article.id}"
        )
        assert foreign_get.status_code == 404, foreign_get.text

        missing_get = await demo_client.get(
            f"/api/v1/knowledge/articles/{_u('none')}"
        )
        assert missing_get.status_code == 404, missing_get.text

        deleted = await demo_client.delete(
            f"/api/v1/knowledge/articles/{own_article.id}"
        )
        assert deleted.status_code == 200, deleted.text

        deleted_again = await demo_client.delete(
            f"/api/v1/knowledge/articles/{own_article.id}"
        )
        assert deleted_again.status_code == 404, deleted_again.text

        foreign_delete = await demo_client.delete(
            f"/api/v1/knowledge/articles/{global_article.id}"
        )
        assert foreign_delete.status_code == 404, foreign_delete.text

        # 本体读写
        ontology = await demo_client.get("/api/v1/knowledge/ontology")
        assert ontology.status_code == 200, ontology.text

        concept_name = _u("概念")
        denied_concept = await demo_client.post(
            "/api/v1/knowledge/ontology",
            json={"name": concept_name, "definition": "d"},
        )
        assert denied_concept.status_code == 403, denied_concept.text

        created = await admin_client.post(
            "/api/v1/knowledge/ontology",
            json={"name": concept_name, "definition": "d", "synonyms": ["同"], "domain": "dom"},
        )
        assert created.status_code == 200, created.text
        created.json()["id"]

        async def _query(q, db, top_k=5, owner_id=None, scope=None):
            return {"concepts": [], "articles": [own_article], "evidence": []}

        monkeypatch.setattr(knowledge_base, "query", _query)
        queried = await demo_client.get("/api/v1/knowledge/query", params={"q": "x"})
        assert queried.status_code == 200, queried.text
        assert queried.json()["articles"][0]["id"] == own_article.id
    finally:
        from app.models.ontology import OntologyConcept

        await _cleanup(KnowledgeArticle, KnowledgeArticle.id.in_([own_article.id, global_article.id]))
        await _cleanup(OntologyConcept, OntologyConcept.name == concept_name)


# ─── roles.py ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_roles_crud_and_guards(demo_client, admin_client, seed_users):
    from app.models.role import Role
    from app.models.user import User

    _admin, normal = seed_users
    role_name = "covrole" + uuid.uuid4().hex[:8]

    try:
        denied = await demo_client.get("/api/v1/roles")
        assert denied.status_code == 403, denied.text

        listed = await admin_client.get("/api/v1/roles")
        assert listed.status_code == 200, listed.text
        assert "items" in listed.json()

        builtin = await admin_client.post(
            "/api/v1/roles", json={"name": "user", "label": "x", "permissions": []}
        )
        assert builtin.status_code == 400, builtin.text

        bad_pattern = await admin_client.post(
            "/api/v1/roles",
            json={"name": "Bad Role", "label": "x", "permissions": []},
        )
        assert bad_pattern.status_code == 422, bad_pattern.text

        unknown_perm = await admin_client.post(
            "/api/v1/roles",
            json={"name": role_name, "label": "x", "permissions": ["nope"]},
        )
        assert unknown_perm.status_code == 400, unknown_perm.text

        created = await admin_client.post(
            "/api/v1/roles",
            json={"name": role_name, "label": "覆盖角色", "permissions": ["agent:manage"]},
        )
        assert created.status_code == 200, created.text

        duplicate = await admin_client.post(
            "/api/v1/roles",
            json={"name": role_name, "label": "x", "permissions": []},
        )
        assert duplicate.status_code == 409, duplicate.text

        put_builtin = await admin_client.put(
            "/api/v1/roles/user",
            json={"name": "user", "label": "x", "permissions": []},
        )
        assert put_builtin.status_code == 400, put_builtin.text

        missing_name = "missing" + uuid.uuid4().hex[:8]
        put_missing = await admin_client.put(
            f"/api/v1/roles/{missing_name}",
            json={"name": missing_name, "label": "x", "permissions": []},
        )
        assert put_missing.status_code == 404, put_missing.text

        put_bad_perm = await admin_client.put(
            f"/api/v1/roles/{role_name}",
            json={"name": role_name, "label": "x", "permissions": ["nope"]},
        )
        assert put_bad_perm.status_code == 400, put_bad_perm.text

        updated = await admin_client.put(
            f"/api/v1/roles/{role_name}",
            json={"name": role_name, "label": "更新", "permissions": ["knowledge:manage"]},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["label"] == "更新"

        del_builtin = await admin_client.delete("/api/v1/roles/user")
        assert del_builtin.status_code == 400, del_builtin.text

        del_missing = await admin_client.delete(
            f"/api/v1/roles/missing{uuid.uuid4().hex[:8]}"
        )
        assert del_missing.status_code == 404, del_missing.text

        async with async_session() as db:
            user = await db.get(User, normal.id)
            user.role = role_name
            await db.commit()
        try:
            in_use = await admin_client.delete(f"/api/v1/roles/{role_name}")
            assert in_use.status_code == 409, in_use.text
        finally:
            async with async_session() as db:
                user = await db.get(User, normal.id)
                user.role = "user"
                await db.commit()

        deleted = await admin_client.delete(f"/api/v1/roles/{role_name}")
        assert deleted.status_code == 200, deleted.text
    finally:
        async with async_session() as db:
            user = await db.get(User, normal.id)
            if user and user.role == role_name:
                user.role = "user"
                await db.commit()
        await _cleanup(Role, Role.name == role_name)


# ─── messages.py ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_messages_and_groups(demo_client, admin_client, seed_users):
    from app.core.team_formation import ORCHESTRATOR_ID
    from app.models.group import AgentGroup, GroupMember
    from app.models.message import Message
    from app.models.task import Task

    admin, normal = seed_users
    agent = await _make_agent(name=_u("ChatAgent"))
    own_task = await _make_task(normal.id, status="completed")
    foreign_task = await _make_task(admin.id, status="completed")
    group_id = f"grp-{own_task.id}"
    foreign_group_id = f"grp-{foreign_task.id}"
    try:
        async with async_session() as db:
            db.add(
                AgentGroup(
                    id=group_id,
                    task_id=own_task.id,
                    status="formed",
                    charter={
                        "protocol": "round_robin",
                        "levels": {"1": {"status": "formed", "consensus": 0.8, "rounds": 1}},
                        "help": [{"node": "n1", "by": agent.id}],
                    },
                )
            )
            db.add(GroupMember(group_id=group_id, agent_id=agent.id, role="member", status="joined"))
            db.add(
                AgentGroup(
                    id=foreign_group_id,
                    task_id=foreign_task.id,
                    status="formed",
                    charter={},
                )
            )
            for sender, group in ((agent.id, group_id), (ORCHESTRATOR_ID, group_id)):
                db.add(
                    Message(
                        msg_id=uuid.uuid4().hex,
                        session_id=own_task.id,
                        sender_id=sender,
                        receiver_id="*",
                        performative="INFORM",
                        content={"api_key": "sk-secret-xyz", "note": "hi"},
                        group_id=group,
                        round=1,
                    )
                )
            db.add(
                Message(
                    msg_id=uuid.uuid4().hex,
                    session_id=foreign_task.id,
                    sender_id=ORCHESTRATOR_ID,
                    receiver_id="*",
                    performative="INFORM",
                    content={"note": "foreign"},
                )
            )
            await db.commit()

        mine = await demo_client.get("/api/v1/messages")
        assert mine.status_code == 200, mine.text
        assert all(m["session_id"] == own_task.id for m in mine.json())
        assert any(m["content"].get("note") == "hi" for m in mine.json())

        filtered = await demo_client.get(
            "/api/v1/messages", params={"session_id": own_task.id, "page": 1, "page_size": 10}
        )
        assert filtered.status_code == 200, filtered.text

        bad_page = await demo_client.get("/api/v1/messages", params={"page": 0})
        assert bad_page.status_code == 422, bad_page.text

        everything = await admin_client.get("/api/v1/messages")
        assert everything.status_code == 200, everything.text
        assert any(m["session_id"] == foreign_task.id for m in everything.json())

        groups = await demo_client.get("/api/v1/messages/groups")
        assert groups.status_code == 200, groups.text
        assert any(g["id"] == group_id for g in groups.json())
        assert all(g["id"] != foreign_group_id for g in groups.json())

        admin_groups = await admin_client.get("/api/v1/messages/groups")
        assert admin_groups.status_code == 200, admin_groups.text

        detail = await demo_client.get(f"/api/v1/messages/groups/{group_id}")
        assert detail.status_code == 200, detail.text
        payload = detail.json()
        assert payload["members"][0]["agent_name"] == agent.name
        assert payload["levels"][0]["level"] == 1
        assert any(m["sender_name"] == "群主" for m in payload["messages"])
        assert any(m["sender_name"] == agent.name for m in payload["messages"])

        denied = await demo_client.get(f"/api/v1/messages/groups/{foreign_group_id}")
        assert denied.status_code == 404, denied.text

        missing = await demo_client.get(f"/api/v1/messages/groups/{_u('none')}")
        assert missing.status_code == 404, missing.text
    finally:
        await _cleanup(Message, Message.session_id.in_([own_task.id, foreign_task.id]))
        await _cleanup(GroupMember, GroupMember.group_id.in_([group_id, foreign_group_id]))
        await _cleanup(AgentGroup, AgentGroup.id.in_([group_id, foreign_group_id]))
        await _cleanup(Task, Task.id.in_([own_task.id, foreign_task.id]))
        await _cleanup(agent.__class__, agent.__class__.id == agent.id)


# ─── 补充分支：agents 校验函数 ──────────────────────────────────────


def test_agents_helpers_more(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import agents as agents_api
    from app.config import settings

    monkeypatch.setattr(
        agents_api.Path,
        "read_text",
        lambda self, encoding=None: (_ for _ in ()).throw(FileNotFoundError()),
    )
    assert agents_api._trusted_agent_names() == set()
    monkeypatch.undo()

    with pytest.raises(HTTPException):
        agents_api._validate_agent_endpoint("http://evil.example.com")
    agents_api._validate_agent_endpoint("http://agent-code:8001")

    assert agents_api._is_internal_host("") is True
    assert agents_api._is_internal_host("localhost") is True
    assert agents_api._is_internal_host("agent-code") is True
    assert agents_api._is_internal_host("8.8.8.8") is False

    public_client = SimpleNamespace(
        client=SimpleNamespace(host="8.8.8.8"), headers={}
    )
    assert agents_api._request_is_internal(public_client) is False

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    real_ip = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.2"),
        headers={"x-real-ip": "1.1.1.1"},
    )
    assert agents_api._request_is_internal(real_ip) is False


@pytest.mark.asyncio
async def test_agents_approve_direct_non_admin(seed_users):
    from fastapi import HTTPException

    from app.api.v1.agents import approve_agent

    request = SimpleNamespace(state=SimpleNamespace(user={"role": "user", "id": "x"}))
    with pytest.raises(HTTPException) as exc:
        await approve_agent(_u("none"), request, None)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_agents_put_endpoint_and_demo_list(admin_client, demo_client):
    from app.models.agent import Agent

    agent = await _make_agent(status="online", endpoint="")
    try:
        updated = await admin_client.put(
            f"/api/v1/agents/{agent.id}",
            json={"endpoint": "http://127.0.0.1:18002", "base_url": "http://127.0.0.1:11434"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["endpoint"] == "http://127.0.0.1:18002"

        mine = await demo_client.get("/api/v1/agents")
        assert mine.status_code == 200, mine.text
        assert isinstance(mine.json(), list)
    finally:
        await _cleanup(Agent, Agent.id == agent.id)


# ─── 补充分支：projects ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_projects_more_branches(demo_client, admin_client, seed_users, monkeypatch, tmp_path):
    from fastapi import HTTPException

    from app.api.v1 import projects as projects_api
    from app.core.virus_scan import ScannerUnavailable, VirusFound
    from app.models.project import Project
    from app.services import storage_quota

    _admin, normal = seed_users

    projects_api._check_archive_member("/")
    with pytest.raises(HTTPException):
        projects_api._safe_project_path(tmp_path, "Z:/outside.txt")

    async def _virus(*args, **kwargs):
        raise VirusFound("EICAR")

    async def _scan_down(*args, **kwargs):
        raise ScannerUnavailable("down")

    monkeypatch.setattr(projects_api, "scan_bytes", _virus)
    with pytest.raises(HTTPException) as exc:
        await projects_api._scan_or_reject("a.py", b"x")
    assert exc.value.status_code == 400

    monkeypatch.setattr(projects_api, "scan_bytes", _scan_down)
    with pytest.raises(HTTPException) as exc2:
        await projects_api._scan_or_reject("a.py", b"x")
    assert exc2.value.status_code == 503
    monkeypatch.undo()

    # 上传时配额超限
    async def _quota_boom(*args, **kwargs):
        raise storage_quota.StorageQuotaExceeded(10, 5, 20)

    async with _make_client() as demo:
        await _login(demo, "demo_user", "Demo@12345")
        monkeypatch.setattr(storage_quota, "assert_within_quota", _quota_boom)
        quota = await demo.post(
            "/api/v1/projects/upload",
            files={"file": ("a.py", b"x", "text/plain")},
        )
        assert quota.status_code == 413, quota.text
        monkeypatch.undo()

    # 删除时磁盘清理失败只告警
    project = await _make_project(owner_id=normal.id)
    pdir = projects_api.PROJECTS_DIR / project.id
    pdir.mkdir(parents=True, exist_ok=True)
    try:
        monkeypatch.setattr(
            projects_api.shutil,
            "rmtree",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("locked")),
        )
        resp = await demo_client.delete(f"/api/v1/projects/{project.id}")
        assert resp.status_code == 200, resp.text
        monkeypatch.undo()
    finally:
        import shutil

        shutil.rmtree(pdir, ignore_errors=True)
        await _cleanup(Project, Project.id == project.id)


@pytest.mark.asyncio
async def test_projects_extract_bad_zip_branch(demo_client, monkeypatch):
    import zipfile as _zipfile

    from app.api.v1 import projects as projects_api

    def _bad(*args, **kwargs):
        raise _zipfile.BadZipFile("bad")

    monkeypatch.setattr(projects_api, "_extract_zip_to_dir", _bad)
    payload = _zip_bytes([("a.py", b"1")])
    resp = await demo_client.post(
        "/api/v1/projects/upload",
        files={"file": ("x.zip", payload, "application/zip")},
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_projects_verify_spec_and_degraded_zero(demo_client, seed_users, monkeypatch):
    from app.api.v1 import projects as projects_api
    from app.core import sandbox as sandbox_module
    from app.models.project import Project
    from app.models.task import Task

    _admin, normal = seed_users
    project = await _make_project(owner_id=normal.id, status_detail={"total_nodes": 0})
    pdir = projects_api.PROJECTS_DIR / project.id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "app.py").write_text("print(1)\n", encoding="utf-8")
    intent = await _make_intent(normal.id, project_id=project.id)
    task = await _make_task(normal.id, intent_id=intent.id, status="completed")
    async with async_session() as db:
        row = await db.get(Task, task.id)
        row.dag_definition = {"project": {"language": "python", "entry_points": ["app.py"]}}
        await db.commit()

    async def _degraded(*args, **kwargs):
        return _FakeVerify(ok=True, verified=False, degraded=["未装 tsc"])

    try:
        monkeypatch.setattr(sandbox_module.verify, "verify_project", _degraded)
        resp = await demo_client.post(f"/api/v1/projects/{project.id}/verify")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "unverified"
        assert "人工导入" in resp.json()["status_detail"]["message"]
    finally:
        from app.models.intent import Intent

        await _cleanup(Task, Task.id == task.id)
        await _cleanup(Intent, Intent.id == intent.id)
        await _cleanup(Project, Project.id == project.id)
        import shutil

        shutil.rmtree(pdir, ignore_errors=True)


# ─── 补充分支：websocket ────────────────────────────────────────────


def _ws_token_for(username: str) -> str:
    from app.core.jwt_utils import create_access_token
    from app.models.user import User
    from tests.conftest import _ensure_seed_users

    async def _run():
        await _ensure_seed_users()
        async with async_session() as db:
            row = (
                await db.execute(select(User).where(User.username == username).limit(1))
            ).scalars().first()
            token = create_access_token(
                row.id, row.role, row.username or "", row.token_version or 0
            )
            user_id = row.id
        from app.core.redis_client import get_redis

        r = await get_redis()
        # 清理历史残留连接名额，避免 5 分钟 TTL 内累计超限
        await r.delete(f"ws:conn:{user_id}")
        return token

    try:
        return asyncio.run(_run())
    finally:
        _reset_redis_globals()


def test_websocket_subscribe_failure(monkeypatch):
    from starlette.testclient import TestClient

    from app.api.v1 import websocket as ws

    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(ws, "get_pubsub_redis", _boom)
    token = _ws_token_for("admin")
    client = TestClient(app, cookies={"iacp_access_token": token})
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"


def _user_id(username: str) -> str:
    from app.models.user import User
    from tests.conftest import _ensure_seed_users

    async def _run():
        await _ensure_seed_users()
        async with async_session() as db:
            row = (
                await db.execute(select(User).where(User.username == username).limit(1))
            ).scalars().first()
            return row.id

    try:
        return asyncio.run(_run())
    finally:
        _reset_redis_globals()


def test_websocket_malformed_and_filtered_events(monkeypatch):
    from starlette.testclient import TestClient

    from app.api.v1 import websocket as ws

    token = _ws_token_for("demo_user")
    normal_id = _user_id("demo_user")

    async def _make_own_task():
        return await _make_task(normal_id, status="running")

    own_task = asyncio.run(_make_own_task())

    class _FakePubSub:
        async def subscribe(self, *args, **kwargs):
            return None

        async def listen(self):
            yield {"type": "message", "channel": b"task_status", "data": "{bad-json"}
            yield {
                "type": "message",
                "channel": b"task_status",
                "data": json.dumps({"task_id": "not-owned", "status": "running"}),
            }
            yield {
                "type": "message",
                "channel": b"task_status",
                "data": json.dumps({"task_id": own_task.id, "status": "running"}),
            }
            await asyncio.sleep(3600)

        async def unsubscribe(self):
            raise RuntimeError("unsubscribe failed")

        async def aclose(self):
            return None

    class _FakeRedis:
        def pubsub(self):
            return _FakePubSub()

    async def _fake_pubsub_redis():
        return _FakeRedis()

    monkeypatch.setattr(ws, "get_pubsub_redis", _fake_pubsub_redis)
    client = TestClient(app, cookies={"iacp_access_token": token})
    try:
        with client.websocket_connect("/api/v1/ws") as sock:
            assert sock.receive_json()["type"] == "snapshot"
            event = sock.receive_json()
            assert event["task_id"] == own_task.id
            assert event["_channel"] == "task_status"
    finally:
        from app.models.task import Task

        asyncio.run(_cleanup(Task, Task.id == own_task.id))


def test_websocket_keepalive_and_idle(monkeypatch):
    import time as _time

    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.api.v1 import websocket as ws

    token = _ws_token_for("admin")

    monkeypatch.setattr(ws, "_WS_PING_INTERVAL", 0.05)
    client = TestClient(app, cookies={"iacp_access_token": token})
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        seen_ping = False
        for _ in range(5):
            msg = sock.receive_json()
            if msg.get("type") == "ping":
                seen_ping = True
                break
        assert seen_ping

    # 保活期间异常 → 只记录日志
    orig = ws._ws_user
    calls = {"n": 0}

    async def _flaky(token_value):
        calls["n"] += 1
        if calls["n"] == 1:
            return await orig(token_value)
        raise RuntimeError("user lookup down")

    monkeypatch.setattr(ws, "_ws_user", _flaky)
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        _time.sleep(0.2)

    # 空闲超时 → 服务端关闭
    monkeypatch.setattr(ws, "_ws_user", orig)
    monkeypatch.setattr(ws, "_WS_PING_INTERVAL", 10.0)
    monkeypatch.setattr(ws, "_WS_IDLE_TIMEOUT", 0.05)
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        with pytest.raises(WebSocketDisconnect):
            for _ in range(10):
                sock.receive_json()


@pytest.mark.asyncio
async def test_websocket_user_error_and_cache_evict(seed_users, monkeypatch):
    from app.api.v1 import websocket as ws
    from app.core.jwt_utils import create_access_token

    admin, normal = seed_users
    token = create_access_token(
        admin.id, admin.role, admin.username or "", admin.token_version or 0
    )

    def _boom_session():
        raise RuntimeError("db down")

    monkeypatch.setattr(ws, "async_session", _boom_session)
    assert await ws._ws_user(token) is None
    monkeypatch.undo()

    ghost = create_access_token(str(uuid.uuid4()), "user", "ghost", 0)
    assert await ws._ws_user(ghost) is None

    task = await _make_task(normal.id)
    cache = {f"t{i}": (False, 0.0) for i in range(513)}
    try:
        assert await ws._may_receive({"task_id": task.id}, {"role": "user", "id": normal.id}, cache) is True
        assert len(cache) == 1
    finally:
        from app.models.task import Task

        await _cleanup(Task, Task.id == task.id)


# ─── 补充分支：executions ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_executions_start_claim_race(seed_users, monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import executions as executions_api

    _admin, normal = seed_users
    request = SimpleNamespace(
        state=SimpleNamespace(user={"role": "user", "id": normal.id}),
        client=None,
        headers={},
    )

    class _Result:
        def __init__(self, scalar=None, rowcount=0):
            self._scalar = scalar
            self.rowcount = rowcount

        def scalar_one_or_none(self):
            return self._scalar

    class _RaceDB:
        def __init__(self, task, new_status):
            self.task = task
            self.new_status = new_status
            self.calls = 0

        async def execute(self, stmt):
            self.calls += 1
            if self.calls == 1:
                return _Result(scalar=self.task)
            return _Result(rowcount=0)

        async def refresh(self, obj):
            obj.status = self.new_status

        async def commit(self):
            return None

    base_task = SimpleNamespace(
        id=_u("task"),
        status="pending",
        runtime_profile="flash",
        owner_id=normal.id,
        intent_id=None,
        execution_id="exec-race",
        state_version=0,
    )

    running_task = SimpleNamespace(**vars(base_task))
    with pytest.raises(HTTPException) as exc:
        await executions_api.start_execution(
            running_task.id, request, _RaceDB(running_task, "running")
        )
    assert exc.value.status_code == 409

    failed_task = SimpleNamespace(**vars(base_task))
    with pytest.raises(HTTPException) as exc2:
        await executions_api.start_execution(
            failed_task.id, request, _RaceDB(failed_task, "failed")
        )
    assert exc2.value.status_code == 400


@pytest.mark.asyncio
async def test_executions_task_accessible_project_owner(seed_users):
    from app.api.v1.executions import _task_accessible
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import Task

    admin, normal = seed_users
    project = await _make_project(admin.id)
    intent = await _make_intent(normal.id, project_id=project.id)
    task = await _make_task(normal.id, intent_id=intent.id, status="pending")
    try:
        async with async_session() as db:
            assert await _task_accessible(db, task, {"role": "user", "id": normal.id}) is False
            assert await _task_accessible(db, task, {"role": "admin", "id": admin.id}) is True
    finally:
        await _cleanup(Task, Task.id == task.id)
        await _cleanup(Intent, Intent.id == intent.id)
        await _cleanup(Project, Project.id == project.id)


@pytest.mark.asyncio
async def test_executions_resume_pro_external(demo_client, seed_users, _no_dispatch, monkeypatch):
    from app.api.v1 import executions as executions_api
    from app.models.task import SubTask, Task

    _admin, normal = seed_users
    task = await _make_task(normal.id, status="failed", runtime_profile="pro")
    await _make_subtask(task.id, node_id="n1", status="pending")
    try:
        monkeypatch.setattr(executions_api, "is_external_mode", lambda: True)
        resp = await demo_client.post(f"/api/v1/executions/{task.id}/resume")
        assert resp.status_code == 200, resp.text
        assert resp.json()["runtime_profile"] == "pro"
        async with async_session() as db:
            row = await db.get(Task, task.id)
            assert int(row.state_version or 0) == 1
    finally:
        await _cleanup(SubTask, SubTask.task_id == task.id)
        await _cleanup(Task, Task.id == task.id)


@pytest.mark.asyncio
async def test_executions_cancel_broken_token_and_message_error(demo_client, seed_users, monkeypatch):
    from app.api.v1 import executions as executions_api
    from app.models.agent import Agent
    from app.models.message import Message
    from app.models.task import Task

    _admin, normal = seed_users
    broken_agent = await _make_agent(
        name=_u("BrokenAgent"), status="busy", endpoint="http://127.0.0.1:1", auth_token_enc="broken"
    )
    task = await _make_task(normal.id, status="pending")
    try:
        async with async_session() as db:
            await executions_api._cancel_remote_agents(db, task.id, {broken_agent.id})

        class _BadMessage:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("message down")

        monkeypatch.setattr(executions_api, "Message", _BadMessage)
        resp = await demo_client.post(f"/api/v1/executions/{task.id}/cancel")
        assert resp.status_code == 200, resp.text
        monkeypatch.undo()
    finally:
        await _cleanup(Message, Message.session_id == task.id)
        await _cleanup(Task, Task.id == task.id)
        await _cleanup(Agent, Agent.id == broken_agent.id)


# ─── 补充分支：uploads ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_uploads_more_errors(demo_client, monkeypatch):
    import zipfile as _zipfile

    from app.api.v1 import uploads as uploads_api
    from app.config import settings
    from app.core import redis_client
    from app.models.upload_session import UploadSession
    from app.services import storage_quota

    # init 阶段配额超限
    async def _quota_boom(*args, **kwargs):
        raise storage_quota.StorageQuotaExceeded(10, 5, 20)

    monkeypatch.setattr(storage_quota, "assert_within_quota", _quota_boom)
    quota = await _init_upload(demo_client)
    assert quota.status_code == 413, quota.text
    monkeypatch.undo()

    # 分片超限
    init = await _init_upload(demo_client)
    sid = init.json()["id"]
    ids = [sid]
    project_id = ""
    try:
        monkeypatch.setattr(settings, "upload_chunk_max_bytes", 10)
        too_big = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/0", content=b"x" * 11
        )
        assert too_big.status_code == 413, too_big.text
        monkeypatch.undo()

        # 已完成会话不能再传分片 / 放弃锁冲突
        await demo_client.put(f"/api/v1/uploads/{sid}/chunks/0", content=b"hello")
        done = await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        assert done.status_code == 200, done.text
        project_id = done.json()["project_id"]
        after_done = await demo_client.put(
            f"/api/v1/uploads/{sid}/chunks/0", content=b"x"
        )
        assert after_done.status_code == 409, after_done.text

        async def _lock_none(*args, **kwargs):
            return None

        abort_init = await _init_upload(demo_client)
        abort_id = abort_init.json()["id"]
        ids.append(abort_id)
        monkeypatch.setattr(redis_client, "acquire_lock", _lock_none)
        abort_locked = await demo_client.post(f"/api/v1/uploads/{abort_id}/abort")
        assert abort_locked.status_code == 409, abort_locked.text
        monkeypatch.undo()

        # 分片文件缺失 → 拼装报错
        missing_init = await _init_upload(demo_client)
        missing_id = missing_init.json()["id"]
        ids.append(missing_id)
        await demo_client.put(f"/api/v1/uploads/{missing_id}/chunks/0", content=b"hello")
        (uploads_api._chunks_dir(missing_id) / "000000.part").unlink()
        missing = await demo_client.post(f"/api/v1/uploads/{missing_id}/complete")
        assert missing.status_code == 400, missing.text

        # 合法 zip 但解压阶段抛 BadZipFile
        zip_payload = _zip_bytes([("a.py", b"1")])
        zip_init = await _init_upload(
            demo_client, filename="ok.zip", total_size=len(zip_payload)
        )
        zip_id = zip_init.json()["id"]
        ids.append(zip_id)
        await demo_client.put(f"/api/v1/uploads/{zip_id}/chunks/0", content=zip_payload)

        from app.api.v1 import projects as projects_api

        def _bad(*args, **kwargs):
            raise _zipfile.BadZipFile("bad")

        monkeypatch.setattr(projects_api, "_extract_zip_to_dir", _bad)
        bad_zip = await demo_client.post(f"/api/v1/uploads/{zip_id}/complete")
        assert bad_zip.status_code == 400, bad_zip.text
        monkeypatch.undo()
    finally:
        from app.models.project import Project

        await _cleanup(UploadSession, UploadSession.id.in_(ids))
        if project_id:
            await _cleanup(Project, Project.id == project_id)


# ─── 补充分支：skills ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_skills_more_upload_branches(admin_client):
    import io as _io

    from fastapi import HTTPException
    from starlette.datastructures import UploadFile as StarletteUploadFile

    from app.api.v1 import skills as skills_api
    from app.models.skill import SkillConfig

    name = _u("bodyskill")
    empty_body = f"---\nname: {name}\ndisplay_name: 空正文\n---\n"
    resp = await admin_client.post(
        "/api/v1/skills/upload",
        files={"file": ("SKILL.md", empty_body.encode("utf-8"), "text/markdown")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["content"] == empty_body.strip()

    big = StarletteUploadFile(
        file=_io.BytesIO(b"a" * (1024 * 1024 + 1)), filename="big.md", size=None
    )
    try:
        async with async_session() as db:
            with pytest.raises(HTTPException) as exc:
                await skills_api.upload_skill_file(file=big, db=db)
            assert exc.value.status_code == 413
    finally:
        await _cleanup(SkillConfig, SkillConfig.name == name)


# ─── 补充分支：knowledge / messages / intents ───────────────────────


@pytest.mark.asyncio
async def test_knowledge_route_level_403(seed_users):
    from fastapi import HTTPException

    from app.api.v1 import knowledge as knowledge_api
    from app.schemas.knowledge import ConceptCreate

    request = SimpleNamespace(
        state=SimpleNamespace(user={"role": "user", "id": "u1", "username": "u"}),
        client=None,
        headers={},
    )
    for call in (
        knowledge_api.rebuild_graph_projection(request),
        knowledge_api.knowledge_clear(request, None),
        knowledge_api.knowledge_ontology_create(ConceptCreate(name="x"), request, None),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_messages_agent_names_orchestrator_only(seed_users):
    from app.api.v1.messages import _agent_names

    async with async_session() as db:
        assert await _agent_names(db, ["orchestrator-01", None, ""]) == {}


# ─── 补充分支：匿名绑定端点 / 掉线复活 ─────────────────────────────


@pytest.mark.asyncio
async def test_agents_anonymous_bind_and_revive(monkeypatch):
    from app.config import settings
    from app.models.agent import Agent

    monkeypatch.setattr(settings, "agent_token", "cov-shared")
    bind_name = _u("BindAgent")
    revive_name = _u("ReviveAgent")
    bind_agent = await _make_agent(
        name=bind_name, status="pending", endpoint="", auth_token_enc=""
    )
    revive_agent = await _make_agent(
        name=revive_name,
        status="offline",
        endpoint="http://127.0.0.1:19051",
        auth_token_enc="",
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
            bound = await anon.post(
                "/api/v1/agents",
                json={
                    "name": bind_name,
                    "type": "code",
                    "endpoint": "http://127.0.0.1:19041",
                },
                headers={"X-Agent-Token": "cov-shared"},
            )
            assert bound.status_code == 201, bound.text
            assert bound.json()["endpoint"] == "http://127.0.0.1:19041"
            assert bound.json()["status"] == "pending"

            revived = await anon.post(
                "/api/v1/agents",
                json={
                    "name": revive_name,
                    "type": "code",
                    "endpoint": "http://127.0.0.1:19051",
                },
                headers={"X-Agent-Token": "cov-shared"},
            )
            assert revived.status_code == 201, revived.text
            assert revived.json()["status"] == "online"
    finally:
        await _cleanup(Agent, Agent.id.in_([bind_agent.id, revive_agent.id]))


def test_websocket_forward_exception_and_keepalive_close(monkeypatch):
    import time as _time

    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from app.api.v1 import websocket as ws

    token = _ws_token_for("admin")

    class _BoomPubSub:
        async def subscribe(self, *args, **kwargs):
            return None

        async def listen(self):
            raise RuntimeError("listen down")
            yield  # pragma: no cover

        async def unsubscribe(self):
            return None

        async def aclose(self):
            return None

    class _BoomRedis:
        def pubsub(self):
            return _BoomPubSub()

    async def _boom_redis():
        return _BoomRedis()

    monkeypatch.setattr(ws, "get_pubsub_redis", _boom_redis)
    client = TestClient(app, cookies={"iacp_access_token": token})
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        _time.sleep(0.1)

    # 保活期间用户失效 → 关闭连接（323-325）
    orig = ws._ws_user
    state = {"n": 0}

    async def _revoked(token_value):
        state["n"] += 1
        if state["n"] == 1:
            return await orig(token_value)
        return None

    monkeypatch.setattr(ws, "_ws_user", _revoked)
    monkeypatch.setattr(ws, "_WS_PING_INTERVAL", 0.05)
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        with pytest.raises(WebSocketDisconnect):
            for _ in range(10):
                sock.receive_json()

    # 保活期间角色变化 → 刷新缓存并继续（327-328）
    state["n"] = 0

    async def _role_changed(token_value):
        state["n"] += 1
        user = await orig(token_value)
        if state["n"] == 1:
            return user
        return {**user, "role": "ops_admin"}

    monkeypatch.setattr(ws, "_ws_user", _role_changed)
    with client.websocket_connect("/api/v1/ws") as sock:
        assert sock.receive_json()["type"] == "snapshot"
        got_ping = False
        for _ in range(6):
            if sock.receive_json().get("type") == "ping":
                got_ping = True
                break
        assert got_ping

