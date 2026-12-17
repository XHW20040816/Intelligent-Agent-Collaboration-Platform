"""用户自建智能体进程托管：管理器与接口测试。

覆盖：
- 端口/令牌分配、重复启动拒绝、launch/stop/info/shutdown；
- 普通用户对自己的智能体可启动/停止，越权返回 404；
- 未绑定模型或密钥时启动返回 400；
- 权限矩阵对 runtime 启停放行（由路由做 owner 校验）。
"""
from __future__ import annotations

import asyncio
import io
import json
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from app.config import settings
from app.core.permissions import required_permission
from app.db import engine
from app.main import app
from app.services import agent_runtime_registry as reg_ctl
from app.services.agent_runtime import AgentRuntimeManager, RuntimePlan

BASE = "http://testserver"


class _FakeProc:
    """替代 subprocess.Popen 的假进程。"""

    def __init__(self, *args, **kwargs):
        self.pid = 43210
        self._rc: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminated = True
        self._rc = -15

    def wait(self, timeout=None):
        return self._rc

    def kill(self):
        self.killed = True
        self._rc = -9


# ─── 管理器单测 ─────────────────────────────────────────────────────


def test_allocate_reserves_until_launch_finishes():
    manager = AgentRuntimeManager()
    manager.allocate("agent-r")
    with pytest.raises(RuntimeError):
        manager.allocate("agent-r")
    # 释放占位后可重新分配
    manager.stop("agent-r")
    again = manager.allocate("agent-r")
    assert again.port > 0
    manager.stop("agent-r")


def test_allocate_clears_reservation_when_port_fails(monkeypatch):
    import app.services.agent_runtime as runtime

    def _boom():
        raise OSError("no port")

    monkeypatch.setattr(runtime, "_allocate_port", _boom)
    manager = AgentRuntimeManager()
    with pytest.raises(OSError):
        manager.allocate("agent-p")
    assert "agent-p" not in manager._pending


def test_allocate_returns_endpoint_and_token():
    manager = AgentRuntimeManager()
    plan = manager.allocate("agent-a")
    assert plan.port > 0
    assert plan.endpoint.startswith("http://")
    assert str(plan.port) in plan.endpoint
    assert len(plan.token) >= 20


def test_allocate_uses_advertise_host_for_cross_container_endpoint(monkeypatch):
    """容器内子进程绑定 0.0.0.0，但落库端点必须是其它容器可达的主机名。"""
    monkeypatch.setattr(settings, "managed_agent_host", "0.0.0.0")
    monkeypatch.setattr(settings, "managed_agent_advertise_host", "backend")
    manager = AgentRuntimeManager()
    plan = manager.allocate("agent-adv")
    assert plan.endpoint == f"http://backend:{plan.port}"
    manager.stop("agent-adv")


def test_launch_and_stop_lifecycle(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    proc = _FakeProc()
    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", lambda *a, **k: proc)

    manager = AgentRuntimeManager()
    plan = RuntimePlan(port=12345, endpoint="http://127.0.0.1:12345", token="tok-123")
    pid = manager.launch(
        "agent-a",
        plan,
        name="我的Agent",
        agent_type="code_agent",
        model="gpt-4o",
        api_format="openai_chat",
        api_key="sk-test",
        base_url="",
    )
    assert pid == 43210
    assert manager.is_running("agent-a") is True
    info = manager.info("agent-a")
    assert info["running"] is True
    assert info["pid"] == 43210
    assert info["endpoint"] == "http://127.0.0.1:12345"

    # 已在运行时再次分配必须拒绝
    with pytest.raises(RuntimeError):
        manager.allocate("agent-a")

    assert manager.stop("agent-a") is True
    assert proc.terminated is True
    assert manager.is_running("agent-a") is False
    assert manager.info("agent-a") == {"running": False}
    # 重复停止返回 False
    assert manager.stop("agent-a") is False


def test_launch_retries_with_another_port_after_early_exit(monkeypatch, tmp_path):
    """端口被抢导致子进程秒退时，换端口重试，而不是把系统竞争报成配置错误。"""
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    spawned: list[_FakeProc] = []

    def _fake_popen(*args, **kwargs):
        proc = _FakeProc()
        # 前两次"启动即退出"（模拟 EADDRINUSE），第三次真正跑起来
        proc._rc = 1 if len(spawned) < 2 else None
        spawned.append(proc)
        return proc

    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", _fake_popen)
    manager = AgentRuntimeManager()
    plan = RuntimePlan(port=12345, endpoint="http://127.0.0.1:12345", token="tok-retry")
    try:
        pid = manager.launch(
            "agent-retry",
            plan,
            name="n",
            agent_type="code_agent",
            model="m",
            api_format="openai_chat",
            api_key="k",
            base_url="",
        )
        assert len(spawned) == 3, "应当重试两次后才成功"
        assert pid == 43210
        info = manager.info("agent-retry")
        assert info["running"] is True
        # 新端口由系统重新分配，不能沿用失败的那一个
        assert info["endpoint"] != plan.endpoint
        assert info["endpoint"].startswith("http://")
    finally:
        manager.stop("agent-retry")


def test_launch_gives_up_after_all_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    proc = _FakeProc()
    proc._rc = 2
    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", lambda *a, **k: proc)

    manager = AgentRuntimeManager()
    plain = RuntimePlan(port=1, endpoint="http://127.0.0.1:1", token="t")
    with pytest.raises(RuntimeError):
        manager.launch(
            "agent-hopeless",
            plain,
            name="n",
            agent_type="code_agent",
            model="m",
            api_format="openai_chat",
            api_key="k",
            base_url="",
        )
    # 占位必须释放，否则这个 agent 再也启动不了
    again = manager.allocate("agent-hopeless")
    assert again.port > 0
    manager.stop("agent-hopeless")


def test_shutdown_managed_agents_reaps_children(monkeypatch):
    """后端退出时要回收托管子进程，失败也不能让退出流程抛错。"""
    import asyncio as _asyncio

    from app.main import shutdown_managed_agents
    from app.services import agent_runtime as runtime_module

    called: dict[str, int] = {}
    monkeypatch.setattr(
        runtime_module.runtime_manager, "shutdown", lambda: called.setdefault("n", 1)
    )
    _asyncio.run(shutdown_managed_agents())
    assert called.get("n") == 1

    def _boom():
        raise OSError("回收失败")

    monkeypatch.setattr(runtime_module.runtime_manager, "shutdown", _boom)
    _asyncio.run(shutdown_managed_agents())  # 不抛异常


def test_launch_closes_log_handle_when_spawn_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))

    def _boom(*args, **kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", _boom)
    manager = AgentRuntimeManager()
    plan = RuntimePlan(port=1, endpoint="http://127.0.0.1:1", token="t")
    with pytest.raises(OSError):
        manager.launch(
            "agent-b",
            plan,
            name="x",
            agent_type="code_agent",
            model="m",
            api_format="openai_chat",
            api_key="k",
            base_url="",
        )
    assert manager.info("agent-b") == {"running": False}


def test_shutdown_stops_all(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    procs: list[_FakeProc] = []

    def _fake_popen(*args, **kwargs):
        proc = _FakeProc()
        procs.append(proc)
        return proc

    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", _fake_popen)
    manager = AgentRuntimeManager()
    for aid in ("a", "b"):
        manager.launch(
            aid,
            RuntimePlan(port=1, endpoint="http://127.0.0.1:1", token="t"),
            name=aid,
            agent_type="code_agent",
            model="m",
            api_format="openai_chat",
            api_key="k",
            base_url="",
        )
    manager.shutdown()
    assert all(p.terminated for p in procs)
    assert manager.running_ids() == []


def test_runtime_permission_is_open_to_owner_route():
    assert required_permission("/api/v1/agents/x/runtime/start", "POST") is None
    assert required_permission("/api/v1/agents/x/runtime/stop", "POST") is None


def test_runtime_supported_allows_multi_worker():
    """多 worker 已由 Redis 控制面（agent_runtime_registry）支持，恒返回可用。

    历史口径是 WEB_CONCURRENCY>1 直接 409；改为注册表 + 停止路由后该限制
    不再成立，此用例锁定新契约，防止门禁被无意恢复。
    """
    from app.services.agent_runtime import runtime_supported

    assert runtime_supported() == (True, "")


def test_managed_runner_maps_type_and_model_env(monkeypatch):
    """托管进程入口把类型简写与 MANAGED_* 模型配置翻译成 agent_server 约定。"""
    from app.workers import managed_agent_runner as runner

    assert runner._normalize_type("code") == "code_agent"
    assert runner._normalize_type("TEST") == "test_agent"
    assert runner._normalize_type("custom") == "custom"

    # 预置占位值，保证 monkeypatch 在用例结束后能还原
    monkeypatch.setenv("LLM_PROVIDER", "placeholder")
    monkeypatch.setenv("MANAGED_LLM_PROVIDER", "managed")
    monkeypatch.setenv("MANAGED_API_KEY", "sk-x")
    monkeypatch.setenv("MANAGED_MODEL", "gpt-x")
    monkeypatch.setenv("MANAGED_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("MANAGED_API_FORMAT", "openai_chat")

    runner._apply_model_env()

    import os

    assert os.environ["LLM_PROVIDER"] == "managed"
    assert os.environ["MANAGED_MODEL"] == "gpt-x"
    assert os.environ["MANAGED_API_KEY"] == "sk-x"
    assert os.environ["MANAGED_BASE_URL"] == "http://127.0.0.1:11434/v1"


# ─── 接口测试 ───────────────────────────────────────────────────────


def _device_headers() -> dict:
    return {"X-Device-Id": f"cov-runtime-{uuid.uuid4().hex}"}


async def _login(client: httpx.AsyncClient, username: str, password: str) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def demo_client(seed_users):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client
    await engine.dispose()


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE
    ) as client:
        await _login(client, "admin", "Admin@12345")
        yield client
    await engine.dispose()


async def _create_my_agent(
    client: httpx.AsyncClient,
    *,
    name: str | None = None,
    model: str = "gpt-4o",
    api_key: str = "sk-test-key",
    base_url: str = "",
) -> dict:
    resp = await client.post(
        "/api/v1/agents/mine",
        json={
            "name": name or f"my-agent-{uuid.uuid4().hex[:8]}",
            "type": "code_agent",
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "api_format": "openai_chat",
            "description": "",
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["managed"] is True
    return data


@pytest.fixture
def fake_runtime(monkeypatch):
    """把路由里的托管管理器替换为可控假实现，避免真正拉起进程。"""
    calls: dict[str, object] = {}

    class _StubManager:
        def allocate(self, agent_id: str) -> RuntimePlan:
            calls["allocated"] = agent_id
            return RuntimePlan(
                port=23456,
                endpoint="http://127.0.0.1:23456",
                token="runtime-token-xyz",
            )

        def launch(self, agent_id: str, plan: RuntimePlan, **kwargs) -> int:
            calls["launched"] = (agent_id, plan, kwargs)
            return 24680

        def stop(self, agent_id: str) -> bool:
            calls["stopped"] = agent_id
            return True

        def info(self, agent_id: str) -> dict:
            return {
                "running": True,
                "pid": 24680,
                "endpoint": "http://127.0.0.1:23456",
            }

        def running_ids(self) -> list[str]:
            # 配额闸门要按"正在跑的托管进程"计数；假实现里只有被 launch 过的
            return [calls["launched"][0]] if "launched" in calls else []

    import app.api.v1.agents as agents_api

    stub = _StubManager()
    monkeypatch.setattr(agents_api, "runtime_manager", stub)
    return calls


@pytest.mark.asyncio
async def test_start_and_stop_own_agent(demo_client, fake_runtime):
    agent = await _create_my_agent(demo_client)
    try:
        started = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["runtime"]["running"] is True
        assert body["runtime"]["pid"] == 24680
        assert body["runtime"]["endpoint"] == "http://127.0.0.1:23456"
        assert body["managed"] is True

        info = await demo_client.get(f"/api/v1/agents/{agent['id']}/runtime")
        assert info.status_code == 200, info.text
        assert info.json()["running"] is True

        stopped = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["stopped"] is True
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_start_persists_and_stop_clears_runtime_token(demo_client, fake_runtime):
    """运行期令牌必须落库，否则子进程心跳第一轮就被 401 打回并自杀。"""
    from sqlalchemy import select

    from app.db import async_session
    from app.models.agent import Agent
    from app.schemas.agent import decrypt_api_key

    agent = await _create_my_agent(demo_client)
    try:
        started = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert started.status_code == 200, started.text

        async with async_session() as db:
            row = (
                await db.execute(select(Agent).where(Agent.id == agent["id"]))
            ).scalar_one()
            assert row.auth_token_enc, "启动后必须写入专属令牌，供心跳鉴权"
            assert decrypt_api_key(row.auth_token_enc) == "runtime-token-xyz"
            assert row.endpoint == "http://127.0.0.1:23456"

        stopped = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/stop")
        assert stopped.status_code == 200, stopped.text

        async with async_session() as db:
            db.expire_all()
            row = (
                await db.execute(select(Agent).where(Agent.id == agent["id"]))
            ).scalar_one()
            assert row.auth_token_enc == "", "停止后令牌必须清掉"
            assert row.endpoint == ""
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_start_rejected_when_global_capacity_full(
    demo_client, fake_runtime, monkeypatch
):
    """进程上限：满了直接 429，而不是继续 npm 式地堆 Python 进程。"""
    monkeypatch.setattr(settings, "managed_agent_max_processes", 1)
    fake_runtime["launched"] = ("someone-else", None, {})  # 已有一个在跑

    agent = await _create_my_agent(demo_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert resp.status_code == 429, resp.text
        assert "上限" in resp.text
        # 被闸门拦住时不应分配端口，更不能拉起进程
        assert "allocated" not in fake_runtime
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_start_rejected_when_user_capacity_full(
    demo_client, fake_runtime, monkeypatch
):
    monkeypatch.setattr(settings, "managed_agent_max_processes", 10)
    monkeypatch.setattr(settings, "managed_agent_max_per_user", 1)

    running = await _create_my_agent(demo_client)
    other = await _create_my_agent(demo_client)
    fake_runtime["launched"] = (running["id"], None, {})
    try:
        resp = await demo_client.post(f"/api/v1/agents/{other['id']}/runtime/start")
        assert resp.status_code == 429, resp.text
        assert "请先停止" in resp.text
    finally:
        for item in (running, other):
            await demo_client.delete(f"/api/v1/agents/{item['id']}")


@pytest.mark.asyncio
async def test_start_requires_model_and_key(demo_client, fake_runtime):
    no_model = await _create_my_agent(demo_client, model="")
    try:
        resp = await demo_client.post(f"/api/v1/agents/{no_model['id']}/runtime/start")
        assert resp.status_code == 400, resp.text
        assert "模型" in resp.text
    finally:
        await demo_client.delete(f"/api/v1/agents/{no_model['id']}")

    no_key = await _create_my_agent(demo_client, api_key="", base_url="")
    try:
        resp = await demo_client.post(f"/api/v1/agents/{no_key['id']}/runtime/start")
        assert resp.status_code == 400, resp.text
        assert "API Key" in resp.text
    finally:
        await demo_client.delete(f"/api/v1/agents/{no_key['id']}")


@pytest.mark.asyncio
async def test_start_global_agent_skips_per_user_quota(
    admin_client, fake_runtime, monkeypatch
):
    """无归属的内置智能体由本地启动器拉起，不占用某用户的名额。"""
    from app.db import async_session
    from app.models.agent import Agent
    from app.schemas.agent import encrypt_api_key

    monkeypatch.setattr(settings, "managed_agent_max_processes", 5)
    monkeypatch.setattr(settings, "managed_agent_max_per_user", 1)
    enc, prefix = encrypt_api_key("sk-global")

    async with async_session() as db:
        agent = Agent(
            name=f"global-{uuid.uuid4().hex[:8]}",
            type="code",
            model="m",
            api_format="openai_chat",
            api_key_hash=enc,
            api_key_prefix=prefix,
            base_url="",
            capabilities=[],
            description="",
            endpoint="",
            status="offline",
            owner_id=None,
        )
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        agent_id = agent.id

    try:
        resp = await admin_client.post(f"/api/v1/agents/{agent_id}/runtime/start")
        assert resp.status_code == 200, resp.text
    finally:
        await admin_client.delete(f"/api/v1/agents/{agent_id}")


@pytest.mark.asyncio
async def test_cannot_start_other_users_agent(demo_client, admin_client, fake_runtime):
    admin_agent = await _create_my_agent(admin_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{admin_agent['id']}/runtime/start")
        assert resp.status_code == 404, resp.text
    finally:
        await admin_client.delete(f"/api/v1/agents/{admin_agent['id']}")


@pytest.mark.asyncio
async def test_runtime_unknown_agent_returns_404(demo_client, fake_runtime):
    resp = await demo_client.get(f"/api/v1/agents/{uuid.uuid4()}/runtime")
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_runtime_endpoints_reject_multi_worker(
    demo_client, fake_runtime, monkeypatch
):
    import app.api.v1.agents as agents_api

    monkeypatch.setattr(
        agents_api, "runtime_supported", lambda: (False, "仅支持单 worker")
    )
    agent = await _create_my_agent(demo_client)
    try:
        info = await demo_client.get(f"/api/v1/agents/{agent['id']}/runtime")
        assert info.status_code == 200
        assert info.json() == {
            "running": False,
            "supported": False,
            "reason": "仅支持单 worker",
        }
        started = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert started.status_code == 409
        stopped = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/stop")
        assert stopped.status_code == 409
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


# ─── 边界分支：启动/停止异常与托管进程入口 ─────────────────────────────


def _plan() -> RuntimePlan:
    return RuntimePlan(port=1, endpoint="http://127.0.0.1:1", token="t")


def _launch(manager: AgentRuntimeManager, agent_id: str = "agent-x", **overrides):
    kwargs = {
        "name": "x",
        "agent_type": "code_agent",
        "model": "m",
        "api_format": "openai_chat",
        "api_key": "k",
        "base_url": "",
    }
    kwargs.update(overrides)
    return manager.launch(agent_id, _plan(), **kwargs)


def test_launch_rejects_missing_runner(monkeypatch, tmp_path):
    import app.services.agent_runtime as runtime

    monkeypatch.setattr(runtime, "_RUNNER", tmp_path / "missing_runner.py")
    manager = AgentRuntimeManager()
    manager.allocate("agent-x")
    with pytest.raises(RuntimeError):
        _launch(manager)
    # launch 失败必须释放启动占位，否则用户重试会一直提示“正在启动”
    assert "agent-x" not in manager._pending


def test_launch_rejects_missing_agent_server(monkeypatch):
    real_is_file = Path.is_file

    def _fake_is_file(self):
        if self.name == "agent_server.py":
            return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", _fake_is_file)
    manager = AgentRuntimeManager()
    with pytest.raises(RuntimeError):
        _launch(manager)


def test_launch_detects_immediate_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    proc = _FakeProc()
    proc._rc = 3
    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", lambda *a, **k: proc)
    manager = AgentRuntimeManager()
    with pytest.raises(RuntimeError):
        _launch(manager, "agent-early")
    assert manager.info("agent-early") == {"running": False}


def test_launch_passes_runtime_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    monkeypatch.setattr(settings, "agent_task_token", "task-token-1")
    monkeypatch.setattr(
        settings, "managed_agent_platform_url", "http://127.0.0.1:8000/api/v1"
    )
    captured: dict = {}

    def _fake_popen(args, **kwargs):
        captured["env"] = kwargs["env"]
        return _FakeProc()

    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", _fake_popen)
    manager = AgentRuntimeManager()
    _launch(
        manager,
        "agent-env",
        api_key="",
        base_url="http://127.0.0.1:11434/v1",
    )
    env = captured["env"]
    assert env["MANAGED_API_KEY"] == "sk-local"
    assert env["MANAGED_BASE_URL"] == "http://127.0.0.1:11434/v1"
    assert env["AGENT_TASK_TOKEN"] == "task-token-1"
    assert env["PLATFORM_URL"] == "http://127.0.0.1:8000/api/v1"
    assert env["AGENT_RUNTIME_TOKEN"] == "t"
    # 平台根凭据不能被子进程继承
    monkeypatch.setenv("JWT_SECRET_KEY", "platform-secret")
    captured.clear()
    _launch(manager, "agent-env2")
    assert "JWT_SECRET_KEY" not in captured["env"]
    assert manager.stop("agent-env2") is True
    assert manager.stop("agent-env") is True


def test_launch_uses_new_session_on_posix(monkeypatch, tmp_path):
    import os as os_module
    from types import SimpleNamespace

    import app.services.agent_runtime as runtime

    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    captured: dict = {}

    def _fake_popen(args, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(runtime.subprocess, "Popen", _fake_popen)
    # 只替换运行时模块看到的 os.name，避免影响 pathlib 选择平台实现
    monkeypatch.setattr(
        runtime, "os", SimpleNamespace(name="posix", environ=os_module.environ)
    )
    manager = AgentRuntimeManager()
    _launch(manager, "agent-posix")
    assert captured["start_new_session"] is True
    manager.stop("agent-posix")


def test_launch_uses_default_log_dir(monkeypatch):
    import app.services.agent_runtime as runtime

    monkeypatch.setattr(settings, "managed_agent_log_dir", "")
    monkeypatch.setattr(
        "app.services.agent_runtime.subprocess.Popen", lambda *a, **k: _FakeProc()
    )
    manager = AgentRuntimeManager()
    log_path = runtime._BACKEND_DIR / "logs" / "managed_agent_covdefault.log"
    try:
        _launch(manager, "covdefault")
    finally:
        manager.stop("covdefault")
        log_path.unlink(missing_ok=True)


def test_info_reports_exit_code_for_dead_process(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    proc = _FakeProc()
    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", lambda *a, **k: proc)
    manager = AgentRuntimeManager()
    _launch(manager, "agent-dead")
    proc._rc = 7
    info = manager.info("agent-dead")
    assert info["running"] is False
    assert info["exit_code"] == 7
    assert manager.running_ids() == []
    assert manager.stop("agent-dead") is True


class _StubbornProc:
    pid = 1

    def __init__(self) -> None:
        self.killed = False

    def poll(self):
        return None

    def terminate(self):
        raise subprocess.TimeoutExpired("proc", 5)

    def wait(self, timeout=None):
        if self.killed:
            raise subprocess.TimeoutExpired("proc", 2)
        return 0

    def kill(self):
        self.killed = True


class _OsErrorProc:
    pid = 1

    def poll(self):
        return None

    def terminate(self):
        raise OSError("terminate failed")

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class _BadHandle:
    def close(self):
        raise OSError("close failed")


def test_launch_skips_task_token_when_unset(monkeypatch, tmp_path):
    """平台未配置任何任务令牌时，子进程环境里不应出现空串变量。"""
    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    monkeypatch.setattr(settings, "agent_task_token", "")
    monkeypatch.setattr(settings, "agent_token", "")
    captured: dict = {}

    def _fake_popen(args, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", _fake_popen)
    manager = AgentRuntimeManager()
    _launch(manager, "agent-notoken")
    assert "AGENT_TASK_TOKEN" not in captured["env"]
    manager.stop("agent-notoken")


def test_stop_skips_terminate_for_already_dead_process():
    """进程已自行退出时，stop 只回收记录与句柄，不再 terminate。"""
    import app.services.agent_runtime as runtime

    manager = AgentRuntimeManager()
    dead = _FakeProc()
    dead._rc = 5
    manager._procs["agent-gone"] = runtime._ManagedProcess(dead, io.BytesIO(), _plan())

    assert manager.stop("agent-gone") is True
    assert dead.terminated is False
    assert dead.killed is False
    assert manager.info("agent-gone") == {"running": False}


def test_stop_escalates_to_kill_on_hang(monkeypatch):
    import app.services.agent_runtime as runtime

    proc = _StubbornProc()
    manager = AgentRuntimeManager()
    manager._procs["hang"] = runtime._ManagedProcess(proc, io.BytesIO(), _plan())
    assert manager.stop("hang") is True
    assert proc.killed is True


def test_stop_swallows_terminate_and_close_errors(monkeypatch):
    import app.services.agent_runtime as runtime

    manager = AgentRuntimeManager()
    manager._procs["oserr"] = runtime._ManagedProcess(
        _OsErrorProc(), _BadHandle(), _plan()
    )
    assert manager.stop("oserr") is True


def test_launch_releases_reservation_on_hard_error(monkeypatch):
    """非"启动即退出"的硬错误（依赖缺失等）不重试，但要释放启动占位。"""
    manager = AgentRuntimeManager()
    manager.allocate("agent-hard")

    def _boom(*args, **kwargs):
        raise RuntimeError("托管运行器缺失")

    monkeypatch.setattr(manager, "_launch_impl", _boom)
    with pytest.raises(RuntimeError):
        _launch(manager, "agent-hard")

    # 占位已释放：同一个 agent 还能重新 allocate（否则永远卡在"正在启动"）
    plan = manager.allocate("agent-hard")
    assert plan.port > 0
    manager.stop("agent-hard")


def test_launch_closes_stale_record_handle(monkeypatch, tmp_path):
    """上一次崩溃留下的进程记录被覆盖时，旧日志句柄必须关掉（否则泄漏 fd）。"""
    import app.services.agent_runtime as runtime

    monkeypatch.setattr(settings, "managed_agent_log_dir", str(tmp_path))
    monkeypatch.setattr("app.services.agent_runtime.subprocess.Popen", lambda *a, **k: _FakeProc())

    manager = AgentRuntimeManager()
    dead = _FakeProc()
    dead._rc = 9
    bad = _BadHandle()
    manager._procs["agent-stale"] = runtime._ManagedProcess(dead, bad, _plan())

    assert _launch(manager, "agent-stale") == 43210
    assert manager.is_running("agent-stale") is True
    manager.stop("agent-stale")


def test_shutdown_continues_when_stop_raises(monkeypatch):
    import app.services.agent_runtime as runtime

    manager = AgentRuntimeManager()
    manager._procs["bad"] = runtime._ManagedProcess(_FakeProc(), io.BytesIO(), _plan())

    def _boom(agent_id: str) -> bool:
        raise RuntimeError("stop failed")

    monkeypatch.setattr(manager, "stop", _boom)
    manager.shutdown()


def test_heartbeat_loop_exits_on_rejected(monkeypatch):
    from app.workers import managed_agent_runner as runner

    class _Resp:
        status_code = 403

    monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp())
    rejected: list[bool] = []
    runner._heartbeat_loop(
        "aid", "http://platform", "tok", 5, lambda: rejected.append(True)
    )
    assert rejected == [True]


def test_heartbeat_rejected_callback_error_is_swallowed(monkeypatch):
    from app.workers import managed_agent_runner as runner

    class _Resp:
        status_code = 401

    def _boom():
        raise RuntimeError("shutdown failed")

    monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp())
    runner._heartbeat_loop("aid", "http://platform", "tok", 5, _boom)


def test_heartbeat_loop_survives_network_error(monkeypatch):
    from app.workers import managed_agent_runner as runner

    class _Stop(Exception):
        pass

    def _boom(*args, **kwargs):
        raise RuntimeError("network down")

    observed: list[float] = []

    def _sleep(seconds: float) -> None:
        observed.append(seconds)
        raise _Stop

    monkeypatch.setattr("httpx.post", _boom)
    monkeypatch.setattr(runner.time, "sleep", _sleep)
    with pytest.raises(_Stop):
        runner._heartbeat_loop("aid", "http://platform", "tok", 7)
    assert observed == [7]


def test_managed_runner_main_requires_env(monkeypatch):
    from app.workers import managed_agent_runner as runner

    monkeypatch.delenv("AGENT_ID", raising=False)
    monkeypatch.delenv("AGENT_RUNTIME_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        runner.main()


def test_managed_runner_main_starts_uvicorn(monkeypatch):
    from app.workers import managed_agent_runner as runner

    monkeypatch.setenv("AGENT_ID", "aid")
    monkeypatch.setenv("AGENT_RUNTIME_TOKEN", "tok")
    monkeypatch.setenv("AGENT_NAME", "demo")
    monkeypatch.setenv("AGENT_TYPE", "code")
    monkeypatch.setenv("AGENT_PORT", "8123")
    monkeypatch.setenv("AGENT_HOST", "127.0.0.1")
    monkeypatch.setenv("PLATFORM_URL", "http://127.0.0.1:8000/api/v1")

    calls: dict = {}

    class _Config:
        def __init__(self, app, **kwargs):
            calls["config"] = kwargs

    class _Server:
        def __init__(self, config):
            self.should_exit = False
            calls["server"] = self

        def run(self):
            calls["ran"] = True

    class _Thread:
        def __init__(self, **kwargs):
            calls["thread"] = kwargs

        def start(self):
            calls["started"] = True

    monkeypatch.setattr(runner, "set_self_token", lambda token: calls.update(token=token))
    monkeypatch.setattr(runner, "_apply_model_env", lambda: calls.update(applied=True))
    monkeypatch.setattr(runner.threading, "Thread", _Thread)
    monkeypatch.setattr(runner.uvicorn, "Config", _Config)
    monkeypatch.setattr(runner.uvicorn, "Server", _Server)

    runner.main()

    assert calls["token"] == "tok"
    assert calls["applied"] is True
    assert calls["started"] is True
    assert calls["config"]["host"] == "127.0.0.1"
    assert calls["config"]["port"] == 8123
    assert calls["ran"] is True
    # 心跳被拒时回调把 should_exit 置位，uvicorn 才会退出
    calls["server"].should_exit = False
    calls["thread"]["args"][-1]()
    assert calls["server"].should_exit is True


# ─── 多 worker 控制面：注册表 / 停止路由 / keepalive ────────────────────


class _FakePubSub:
    def __init__(self, store, channel):
        self._store = store
        self._channel = channel

    async def subscribe(self, *channels):
        return True

    async def listen(self):
        # 测试不真正消费：直接挂起，由 cancel 收尾
        await asyncio.Event().wait()
        yield {}  # pragma: no cover - 不可达，仅为满足 async generator 形状

    async def aclose(self):
        return True


class _FakeRedis:
    """注册表用到的最小 Redis 面。publish 到 CTL 通道时自动模拟属主回 ACK。"""

    def __init__(self, *, fail=False, auto_ack=True):
        self.store: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []
        self.fail = fail
        self.auto_ack = auto_ack

    async def set(self, key, value, ex=None, nx=False):
        if self.fail:
            raise RuntimeError("redis down")
        if nx and key in self.store:
            return None
        self.store[key] = value if isinstance(value, str) else value.decode()
        # 模拟属主 worker：收到停止指令立即写 ACK（调用方随后 get 到）
        if self.auto_ack and key.startswith(reg_ctl.CTL_CHANNEL):
            pass
        return True

    async def get(self, key):
        if self.fail:
            raise RuntimeError("redis down")
        return self.store.get(key)

    async def exists(self, key):
        if self.fail:
            raise RuntimeError("redis down")
        return 1 if key in self.store else 0

    async def delete(self, key):
        if self.fail:
            raise RuntimeError("redis down")
        return self.store.pop(key, None)

    def scan_iter(self, match=None, count=None):
        prefix = match.rstrip("*") if match else ""

        async def _gen():
            if self.fail:
                raise RuntimeError("redis down")
            for k in list(self.store):
                if k.startswith(prefix):
                    yield k

        return _gen()

    async def publish(self, channel, data):
        if self.fail:
            raise RuntimeError("redis down")
        self.published.append((channel, data))
        if self.auto_ack and channel == reg_ctl.CTL_CHANNEL:
            payload = json.loads(data)
            self.store[f"{reg_ctl.ACK_PREFIX}{payload['req']}"] = json.dumps(
                {"ok": True, "worker": payload["worker"]}
            )

    def pubsub(self):
        return _FakePubSub(self.store, reg_ctl.CTL_CHANNEL)


def _fake_redis(monkeypatch, *, fail=False, **kwargs):
    fake = _FakeRedis(fail=fail, **kwargs)
    monkeypatch.setattr(reg_ctl, "get_redis", lambda: _return(fake))
    # ctl_loop 的订阅走 pubsub 专用池（业务池默认 5 秒读超时会打断空闲订阅）
    monkeypatch.setattr(reg_ctl, "get_pubsub_redis", lambda: _return(fake))
    return fake


async def _return(value):
    return value


def test_registry_reserve_is_atomic_across_workers(monkeypatch):
    fake = _fake_redis(monkeypatch)
    agent_id = "agent-r1"
    assert asyncio.run(reg_ctl.reserve(agent_id)) is True
    # 第二个 worker 再预留同一 Agent：SET NX 失败
    fake.published.clear()
    assert asyncio.run(reg_ctl.reserve(agent_id)) is False


def test_registry_fail_open(monkeypatch):
    """Redis 故障时注册表操作降级：reserve 放行、查询返回未知，不阻塞生命周期。"""
    _fake_redis(monkeypatch, fail=True)
    assert asyncio.run(reg_ctl.reserve("agent-rf")) is True  # 放行（单 worker 语义）
    assert asyncio.run(reg_ctl.get_entry("agent-rf")) is None
    assert asyncio.run(reg_ctl.has_entry("agent-rf")) is None  # 未知 ≠ 失主
    assert asyncio.run(reg_ctl.running_ids()) == set()
    assert asyncio.run(reg_ctl.request_remote_stop("agent-rf", {"worker": "1"}, timeout=0.2)) is None


def test_registry_heartbeat_owned_renews_and_drops_dead(monkeypatch):
    fake = _fake_redis(monkeypatch)
    import app.services.agent_runtime as runtime_mod

    asyncio.run(
        reg_ctl.register(
            "agent-alive",
            {"pid": 1, "endpoint": "http://127.0.0.1:1", "started_at": 0.0},
        )
    )
    # 注册表 key 会带本进程 worker 标识；再造一条别人 worker 的条目
    other = json.dumps({
        "worker": "99999",
        "pid": 2,
        "endpoint": "http://127.0.0.1:2",
        "state": "running",
    })
    fake.store[f"{reg_ctl.MANAGED_PREFIX}agent-foreign"] = other

    monkeypatch.setattr(
        runtime_mod.runtime_manager, "is_running", lambda aid: aid == "agent-alive"
    )
    renewed = asyncio.run(reg_ctl.heartbeat_owned())
    assert renewed == 1
    # 属主崩溃（is_running False）的条目被清理，别人的条目不受影响
    fake.store[f"{reg_ctl.MANAGED_PREFIX}agent-dead"] = json.dumps({
        "worker": reg_ctl.worker_key(),
        "pid": 3,
        "state": "running",
    })
    renewed = asyncio.run(reg_ctl.heartbeat_owned())
    assert renewed == 1
    assert f"{reg_ctl.MANAGED_PREFIX}agent-dead" not in fake.store
    assert f"{reg_ctl.MANAGED_PREFIX}agent-foreign" in fake.store


def test_remote_stop_routes_to_owner_and_acks(monkeypatch):
    fake = _fake_redis(monkeypatch)
    asyncio.run(
        reg_ctl.register(
            "agent-stop",
            {"pid": 7, "endpoint": "http://127.0.0.1:7", "started_at": 0.0},
        )
    )
    entry = asyncio.run(reg_ctl.get_entry("agent-stop"))
    ack = asyncio.run(reg_ctl.request_remote_stop("agent-stop", entry))
    assert ack == {"ok": True, "worker": reg_ctl.worker_key()}
    assert fake.published and fake.published[0][0] == reg_ctl.CTL_CHANNEL


def test_remote_stop_timeout_reports_unconfirmed(monkeypatch):
    _fake_redis(monkeypatch, auto_ack=False)
    ack = asyncio.run(
        reg_ctl.request_remote_stop("agent-x", {"worker": "12345"}, timeout=0.3)
    )
    assert ack is None


def test_ctl_message_stops_local_process_and_acks(monkeypatch):
    fake = _fake_redis(monkeypatch)
    import app.services.agent_runtime as runtime_mod

    stopped: list[str] = []
    monkeypatch.setattr(
        runtime_mod.runtime_manager, "stop", lambda aid: stopped.append(aid) or True
    )
    asyncio.run(
        reg_ctl.register(
            "agent-ctl", {"pid": 9, "endpoint": "http://127.0.0.1:9", "started_at": 0.0}
        )
    )
    asyncio.run(
        reg_ctl._handle_ctl_message({
            "req": "r1",
            "action": "stop",
            "agent_id": "agent-ctl",
            "worker": reg_ctl.worker_key(),
        })
    )
    assert stopped == ["agent-ctl"]
    assert f"{reg_ctl.MANAGED_PREFIX}agent-ctl" not in fake.store
    assert json.loads(fake.store[f"{reg_ctl.ACK_PREFIX}r1"])["ok"] is True


def test_ctl_message_ignores_foreign_owner(monkeypatch):
    fake = _fake_redis(monkeypatch)
    import app.services.agent_runtime as runtime_mod

    stopped: list[str] = []
    monkeypatch.setattr(
        runtime_mod.runtime_manager, "stop", lambda aid: stopped.append(aid) or True
    )
    fake.store[f"{reg_ctl.MANAGED_PREFIX}agent-far"] = json.dumps({
        "worker": "424242",  # 不是当前进程
        "state": "running",
    })
    asyncio.run(
        reg_ctl._handle_ctl_message({
            "req": "r2",
            "action": "stop",
            "agent_id": "agent-far",
            "worker": "424242",
        })
    )
    assert stopped == []
    assert f"{reg_ctl.ACK_PREFIX}r2" not in fake.store


@pytest.mark.asyncio
async def test_runtime_status_reports_remote_entry(demo_client, fake_runtime, monkeypatch):
    """句柄不在本 worker 时，状态接口读注册表如实报告 remote 运行态。"""
    import app.api.v1.agents as agents_api

    class _StubInfo:
        def info(self, agent_id):
            return {"running": False}

        def stop(self, agent_id):
            return False

        def running_ids(self):
            return []

    monkeypatch.setattr(agents_api, "runtime_manager", _StubInfo())
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "get_entry",
        lambda aid: _return({
            "worker": "31337",
            "pid": 31337,
            "endpoint": "http://127.0.0.1:31337",
            "state": "running",
            "started_at": 1.0,
        }),
    )
    agent = await _create_my_agent(demo_client)
    try:
        info = await demo_client.get(f"/api/v1/agents/{agent['id']}/runtime")
        assert info.status_code == 200, info.text
        body = info.json()
        assert body["running"] is True
        assert body["remote"] is True
        assert body["worker"] == "31337"
        assert body["endpoint"] == "http://127.0.0.1:31337"
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_stop_routes_to_owner_worker(demo_client, fake_runtime, monkeypatch):
    """本 worker 无句柄时，停止经 Redis 路由到属主并等 ACK，端点被清理。"""
    import app.api.v1.agents as agents_api

    class _StubNoLocal:
        def info(self, agent_id):
            return {"running": False}

        def stop(self, agent_id):
            return False

        def running_ids(self):
            return []

    monkeypatch.setattr(agents_api, "runtime_manager", _StubNoLocal())
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "get_entry",
        lambda aid: _return({"worker": "777", "state": "running", "pid": 777}),
    )
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "request_remote_stop",
        lambda aid, entry, timeout=6.0: _return({"ok": True, "worker": "777"}),
    )
    agent = await _create_my_agent(demo_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/stop")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["stopped"] is True and body["remote"] is True
        assert body["worker"] == "777"
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_stop_unconfirmed_returns_503(demo_client, fake_runtime, monkeypatch):
    """属主无 ACK 时诚实报错，不做"只清 DB 端点"的假停止。"""
    import app.api.v1.agents as agents_api

    class _StubNoLocal:
        def info(self, agent_id):
            return {"running": False}

        def stop(self, agent_id):
            return False

        def running_ids(self):
            return []

    monkeypatch.setattr(agents_api, "runtime_manager", _StubNoLocal())
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "get_entry",
        lambda aid: _return({"worker": "778", "state": "running"}),
    )
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "request_remote_stop",
        lambda aid, entry, timeout=6.0: _return(None),
    )
    agent = await _create_my_agent(demo_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/stop")
        assert resp.status_code == 503, resp.text
    finally:
        # delete 也会走远程停止：直接放行 ACK，避免用例挂在清理阶段
        monkeypatch.setattr(
            agents_api.agent_runtime_registry,
            "request_remote_stop",
            lambda aid, entry, timeout=6.0: _return({"ok": True, "worker": "778"}),
        )
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_start_conflict_when_reserved_by_other_worker(
    demo_client, fake_runtime, monkeypatch
):
    import app.api.v1.agents as agents_api

    monkeypatch.setattr(
        agents_api.agent_runtime_registry, "reserve", lambda aid, ttl=30: _return(False)
    )
    agent = await _create_my_agent(demo_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert resp.status_code == 409, resp.text
        assert "其它 worker" in resp.json()["detail"]
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


@pytest.mark.asyncio
async def test_start_failure_releases_cross_worker_reservation(
    demo_client, fake_runtime, monkeypatch
):
    """启动失败必须释放跨 worker 预留，否则 TTL 内谁都启不了这个 Agent。"""
    import app.api.v1.agents as agents_api

    deleted: list[str] = []

    class _BoomManager:
        def allocate(self, agent_id):
            raise RuntimeError("端口分配失败")

        def stop(self, agent_id):
            return False

        def running_ids(self):
            return []

        def info(self, agent_id):
            return {"running": False}

    monkeypatch.setattr(agents_api, "runtime_manager", _BoomManager())
    monkeypatch.setattr(
        agents_api.agent_runtime_registry,
        "delete_entry",
        lambda aid: deleted.append(aid) or _return(None),
    )
    agent = await _create_my_agent(demo_client)
    try:
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert resp.status_code == 400, resp.text
        assert deleted == [agent["id"]]
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")


def test_heartbeat_keepalive_exits_after_three_misses(monkeypatch):
    """属主注册表条目消失：连续 3 次 keepalive=false 后 runner 自行退出。"""
    from app.workers import managed_agent_runner as runner

    monkeypatch.setenv("MANAGED_KEEPALIVE", "1")
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)

    class _Resp:
        status_code = 200

        def json(self):
            return {"keepalive": False}

    monkeypatch.setattr("httpx.post", lambda *a, **k: _Resp())
    rejected: list[bool] = []
    runner._heartbeat_loop(
        "aid", "http://platform", "tok", 5, lambda: rejected.append(True)
    )
    assert rejected == [True]


def _make_hb_resp(keepalive: bool):
    class _Resp:
        status_code = 200

        def json(self):
            return {"keepalive": keepalive}

    return _Resp()


def test_heartbeat_keepalive_single_miss_does_not_exit(monkeypatch):
    """注册表 TTL 抖动（单次 False）不杀进程；恢复 True 后计数清零。"""
    from app.workers import managed_agent_runner as runner

    monkeypatch.setenv("MANAGED_KEEPALIVE", "1")
    responses = [
        _make_hb_resp(False),
        _make_hb_resp(False),
        _make_hb_resp(True),
        _make_hb_resp(True),
    ]
    calls = {"n": 0}

    def _post(*a, **k):
        resp = responses[min(calls["n"], len(responses) - 1)]
        calls["n"] += 1
        return resp

    monkeypatch.setattr("httpx.post", _post)
    rejected: list[bool] = []
    misses = 0
    for _ in range(len(responses)):
        should_exit, misses = runner._heartbeat_once(
            "aid", "http://platform", "tok", True, misses,
            lambda: rejected.append(True),
        )
        assert not should_exit
    assert rejected == []


def test_heartbeat_non_managed_agent_ignores_keepalive(monkeypatch):
    """launch_agents.py 独立启动的 Agent（无 MANAGED_KEEPALIVE）不受判定影响。"""
    from app.workers import managed_agent_runner as runner

    monkeypatch.delenv("MANAGED_KEEPALIVE", raising=False)
    monkeypatch.setattr("httpx.post", lambda *a, **k: _make_hb_resp(False))
    rejected: list[bool] = []
    misses = 0
    for _ in range(4):
        should_exit, misses = runner._heartbeat_once(
            "aid", "http://platform", "tok", False, misses,
            lambda: rejected.append(True),
        )
        assert not should_exit
    assert rejected == []


def test_heartbeat_keepalive_misses_accumulate(monkeypatch):
    """misses 跨迭代累积：连续三次 False → 第三次判定失主退出。"""
    from app.workers import managed_agent_runner as runner

    monkeypatch.setenv("MANAGED_KEEPALIVE", "1")
    monkeypatch.setattr("httpx.post", lambda *a, **k: _make_hb_resp(False))
    rejected: list[bool] = []
    misses = 0
    for i in range(3):
        should_exit, misses = runner._heartbeat_once(
            "aid", "http://platform", "tok", True, misses,
            lambda: rejected.append(True),
        )
        assert should_exit is (i == 2)
    assert rejected == [True]


# ─── 控制面补充：循环体 / 重连 / 退出清理 / 错误分支 ─────────────────────


class _ScriptedPubSub:
    """按脚本吐消息后自然结束的 pubsub，驱动 ctl_loop 单轮消费。"""

    def __init__(self, messages):
        self._messages = messages
        self.closed = False

    async def subscribe(self, *channels):
        return True

    async def listen(self):
        for msg in self._messages:
            yield msg

    async def aclose(self):
        self.closed = True


def test_ctl_loop_processes_messages_and_closes(monkeypatch):
    """ctl_loop：跳过非 message/非法 JSON，处理合法停止指令并干净关闭。"""
    import app.services.agent_runtime as runtime_mod

    fake = _fake_redis(monkeypatch)
    stopped: list[str] = []
    monkeypatch.setattr(
        runtime_mod.runtime_manager, "stop", lambda aid: stopped.append(aid) or True
    )
    asyncio.run(
        reg_ctl.register(
            "agent-loop", {"pid": 11, "endpoint": "http://127.0.0.1:11", "started_at": 0.0}
        )
    )
    pubsub = _ScriptedPubSub([
        {"type": "subscribe"},  # 非 message：跳过
        {"type": "message", "data": b"not-json"},  # 非法 JSON：跳过
        {
            "type": "message",
            "data": json.dumps({
                "req": "r9",
                "action": "stop",
                "agent_id": "agent-loop",
                "worker": reg_ctl.worker_key(),
            }).encode(),
        },
    ])
    monkeypatch.setattr(fake, "pubsub", lambda: pubsub)
    asyncio.run(reg_ctl.ctl_loop())
    assert stopped == ["agent-loop"]
    assert json.loads(fake.store[f"{reg_ctl.ACK_PREFIX}r9"])["ok"] is True
    assert pubsub.closed is True


def test_ctl_loop_resilient_retries_after_failure(monkeypatch):
    calls = {"n": 0}

    async def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("redis down")
        raise asyncio.CancelledError()

    monkeypatch.setattr(reg_ctl, "ctl_loop", _flaky)
    monkeypatch.setattr(reg_ctl.asyncio, "sleep", lambda s: _return(None))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reg_ctl.ctl_loop_resilient())
    assert calls["n"] == 2


def test_release_owned_entries_keeps_foreign(monkeypatch):
    fake = _fake_redis(monkeypatch)
    fake.store[f"{reg_ctl.MANAGED_PREFIX}mine"] = json.dumps({
        "worker": reg_ctl.worker_key(), "state": "running",
    })
    fake.store[f"{reg_ctl.MANAGED_PREFIX}theirs"] = json.dumps({
        "worker": "8888", "state": "running",
    })
    asyncio.run(reg_ctl.release_owned_entries())
    assert f"{reg_ctl.MANAGED_PREFIX}mine" not in fake.store
    assert f"{reg_ctl.MANAGED_PREFIX}theirs" in fake.store


def test_registry_error_branches_swallow(monkeypatch):
    """Redis 故障：所有注册表操作降级到默认值，不抛异常。"""
    fake = _fake_redis(monkeypatch, fail=True)
    fake.store[f"{reg_ctl.MANAGED_PREFIX}x"] = json.dumps({
        "worker": reg_ctl.worker_key(), "state": "running",
    })
    asyncio.run(reg_ctl.register("a", {"pid": 1}))
    assert asyncio.run(reg_ctl.get_entry("a")) is None
    asyncio.run(reg_ctl.delete_entry("a"))
    assert asyncio.run(reg_ctl.running_ids()) == set()
    assert asyncio.run(reg_ctl.heartbeat_owned()) == 0
    assert asyncio.run(reg_ctl.request_remote_stop("a", {"worker": "1"}, timeout=0.1)) is None


def test_ctl_message_early_returns(monkeypatch):
    """空 agent_id / 条目缺失 / 属主不匹配：不操作、不回 ACK。"""
    fake = _fake_redis(monkeypatch)
    import app.services.agent_runtime as runtime_mod

    stopped: list[str] = []
    monkeypatch.setattr(
        runtime_mod.runtime_manager, "stop", lambda aid: stopped.append(aid) or True
    )
    # 空 agent_id
    asyncio.run(reg_ctl._handle_ctl_message({"req": "e1", "action": "stop"}))
    # 注册表查无条目
    asyncio.run(reg_ctl._handle_ctl_message({
        "req": "e2", "action": "stop", "agent_id": "ghost", "worker": reg_ctl.worker_key(),
    }))
    assert stopped == []
    assert not [k for k in fake.store if k.startswith(reg_ctl.ACK_PREFIX)]


def test_ctl_message_owner_alive_but_stop_fails(monkeypatch):
    """属主确认但 stop 失败：ACK 写 ok=False，条目保留（未停止不能删）。"""
    fake = _fake_redis(monkeypatch)
    import app.services.agent_runtime as runtime_mod

    monkeypatch.setattr(runtime_mod.runtime_manager, "stop", lambda aid: False)
    asyncio.run(
        reg_ctl.register(
            "agent-stuck", {"pid": 5, "endpoint": "http://127.0.0.1:5", "started_at": 0.0}
        )
    )
    asyncio.run(reg_ctl._handle_ctl_message({
        "req": "e3", "action": "stop",
        "agent_id": "agent-stuck", "worker": reg_ctl.worker_key(),
    }))
    assert json.loads(fake.store[f"{reg_ctl.ACK_PREFIX}e3"])["ok"] is False
    assert f"{reg_ctl.MANAGED_PREFIX}agent-stuck" in fake.store


def test_heartbeat_owned_drops_corrupt_entry(monkeypatch):
    fake = _fake_redis(monkeypatch)
    fake.store[f"{reg_ctl.MANAGED_PREFIX}corrupt"] = "not-json{"
    assert asyncio.run(reg_ctl.heartbeat_owned()) == 0
    assert f"{reg_ctl.MANAGED_PREFIX}corrupt" not in fake.store


def test_running_ids_handles_bytes_keys(monkeypatch):
    fake = _fake_redis(monkeypatch)
    fake.store[f"{reg_ctl.MANAGED_PREFIX}b1"] = json.dumps({"worker": "1"})
    # scan_iter 产出 bytes key：running_ids 应正确解码
    fake.scan_iter = lambda match=None, count=None: _byte_scan(
        [f"{reg_ctl.MANAGED_PREFIX}b1".encode()]
    )
    assert asyncio.run(reg_ctl.running_ids()) == {"b1"}


async def _byte_scan(keys):
    for k in keys:
        yield k


def test_registry_decodes_bytes_values(monkeypatch):
    """真 redis-py 会返回 bytes：注册表读写需兼容 bytes key/value。"""
    fake = _fake_redis(monkeypatch)
    # bytes value
    fake.store[f"{reg_ctl.MANAGED_PREFIX}b-entry"] = json.dumps({
        "worker": reg_ctl.worker_key(), "state": "running", "pid": 3,
    }).encode()
    entry = asyncio.run(reg_ctl.get_entry("b-entry"))
    assert entry["state"] == "running"
    # bytes raw in request_remote_stop 轮询
    asyncio.run(reg_ctl.request_remote_stop("b-entry", {"worker": reg_ctl.worker_key()}, timeout=0.5))
    # heartbeat_owned 收到 bytes raw：正常续期
    import app.services.agent_runtime as runtime_mod

    monkeypatch.setattr(runtime_mod.runtime_manager, "is_running", lambda aid: True)
    renewed = asyncio.run(reg_ctl.heartbeat_owned())
    assert renewed == 1


@pytest.mark.asyncio
async def test_start_writes_token_before_launch_and_rolls_back(
    demo_client, monkeypatch
):
    """令牌必须「先落库、后拉进程」，启动失败再回滚干净。

    反序（先 launch、后 commit）会留出一个真窗口：子进程起来第一件事就是打
    心跳，鉴权读到空令牌或上一轮旧令牌 → 401 → 子进程按"令牌失效"自杀，
    接口却回报"启动成功"，endpoint 落库后指向一个已经死掉的进程。
    """
    from sqlalchemy import select

    import app.api.v1.agents as agents_api
    from app.db import async_session
    from app.models.agent import Agent

    order: list[str] = []
    seen_at_launch: list[list[str]] = []

    class _StubManager:
        def allocate(self, agent_id: str) -> RuntimePlan:
            return RuntimePlan(
                port=23456,
                endpoint="http://127.0.0.1:23456",
                token="runtime-token-xyz",
            )

        def launch(self, agent_id: str, plan: RuntimePlan, **kwargs) -> int:
            # 记录 launch 发生时刻的既有动作序列：此时应已 encrypt 过
            seen_at_launch.append(list(order))
            raise RuntimeError("子进程启动失败")

        def stop(self, agent_id: str) -> bool:
            return False

        def info(self, agent_id: str) -> dict:
            return {"running": False}

        def running_ids(self) -> list[str]:
            return []

    original_encrypt = agents_api.encrypt_api_key

    def _spy_encrypt(raw: str):
        order.append("encrypt")
        return original_encrypt(raw)

    monkeypatch.setattr(agents_api, "runtime_manager", _StubManager())
    monkeypatch.setattr(agents_api, "encrypt_api_key", _spy_encrypt)

    agent = await _create_my_agent(demo_client)
    try:
        # 建 Agent 时也走 encrypt_api_key（加密 api_key），先清空只留启动这一段
        order.clear()
        resp = await demo_client.post(f"/api/v1/agents/{agent['id']}/runtime/start")
        assert resp.status_code == 400, resp.text
        # launch 被调用时令牌已写进 ORM 对象，紧随其后的 commit 才会落库
        assert seen_at_launch == [["encrypt"]]

        async with async_session() as db:
            row = (
                await db.execute(select(Agent).where(Agent.id == agent["id"]))
            ).scalar_one()
            assert row.auth_token_enc == "", "启动失败必须回滚令牌，不留悬空钥匙"
            assert row.endpoint == ""
    finally:
        await demo_client.delete(f"/api/v1/agents/{agent['id']}")
