"""用户自建智能体进程托管：管理器与接口测试。

覆盖：
- 端口/令牌分配、重复启动拒绝、launch/stop/info/shutdown；
- 普通用户对自己的智能体可启动/停止，越权返回 404；
- 未绑定模型或密钥时启动返回 400；
- 权限矩阵对 runtime 启停放行（由路由做 owner 校验）。
"""
from __future__ import annotations

import io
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


def test_runtime_supported_requires_single_worker(monkeypatch):
    from app.services.agent_runtime import runtime_supported

    monkeypatch.setattr("app.config.get_worker_count", lambda: 1)
    assert runtime_supported() == (True, "")
    monkeypatch.setattr("app.config.get_worker_count", lambda: 4)
    ok, reason = runtime_supported()
    assert ok is False and "WEB_CONCURRENCY=4" in reason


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
