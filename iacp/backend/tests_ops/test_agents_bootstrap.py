"""``shared.bootstrap`` 的启动引导：注册、专属令牌落盘、心跳与失效重注册。

打桩边界：httpx（注册/心跳）、端口监听（uvicorn 由 agent_server 负责，这里替换
``run_agent_server``）、``asyncio.sleep``（把退避循环变成可断言的有限步）。
"""
from __future__ import annotations

import asyncio
import json
import os
import types

import httpx
import pytest
from helpers import patch_async_client
from shared import agent_server, bootstrap

# ─── 小工具 ──────────────────────────────────────────────────────────


def _spec() -> bootstrap.AgentSpec:
    return bootstrap.AgentSpec(
        agent_type="code_agent",
        agent_name="CodeAgent-01",
        port=8001,
        capabilities=[{"name": "code_generation"}],
        description="代码生成",
    )


class _StopLoop(Exception):
    """用于从无限心跳循环里退出。"""


def _patch_bootstrap_asyncio(monkeypatch, sleep_impl):
    """只替换 bootstrap 模块看到的 asyncio.sleep，不动全局 asyncio。

    直接 monkeypatch asyncio.sleep 会影响 pytest-asyncio 自身；
    这里给 bootstrap 一个只改 sleep 的命名空间代理。
    """
    shim = types.SimpleNamespace(
        sleep=sleep_impl,
        to_thread=asyncio.to_thread,
        create_task=asyncio.create_task,
        run=asyncio.run,
    )
    monkeypatch.setattr(bootstrap, "asyncio", shim)
    return shim


def _fast_sleep(monkeypatch, stop_after: int):
    delays: list[float] = []
    state = {"n": 0}

    async def fake_sleep(delay):
        delays.append(delay)
        state["n"] += 1
        if state["n"] >= stop_after:
            raise _StopLoop

    _patch_bootstrap_asyncio(monkeypatch, fake_sleep)
    return delays


def _queue_handler(responses: list[httpx.Response]):
    pending = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if pending:
            return pending.pop(0)
        return httpx.Response(200, json={"ok": True})

    return handler


# ─── 环境与令牌文件 ──────────────────────────────────────────────────


def test_env_falls_back_when_missing_or_empty(monkeypatch):
    monkeypatch.setenv("IACP_X", "value")
    monkeypatch.setenv("IACP_EMPTY", "")

    assert bootstrap._env("IACP_X", "default") == "value"
    assert bootstrap._env("IACP_EMPTY", "default") == "default"
    monkeypatch.delenv("IACP_UNSET", raising=False)
    assert bootstrap._env("IACP_UNSET", "default") == "default"


def test_token_file_uses_state_dir_and_sanitizes_name(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))

    path = bootstrap._token_file("Code Agent/01!")

    # 文件名里的非法字符被剔除，避免路径穿越或非法文件名
    assert path == os.path.join(str(tmp_path), "CodeAgent01.token")


def test_token_file_defaults_to_home_dir(monkeypatch):
    monkeypatch.delenv("AGENT_STATE_DIR", raising=False)

    path = bootstrap._token_file("DocAgent-01")

    assert path.startswith(os.path.expanduser("~"))
    assert path.endswith("DocAgent-01.token")


def test_token_file_uses_placeholder_for_symbol_only_name(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))

    assert bootstrap._token_file("///").endswith("agent.token")


def test_read_saved_token_returns_empty_when_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))

    assert bootstrap._read_saved_token("CodeAgent-01") == ""


def test_save_and_read_token_roundtrip(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))

    bootstrap._save_token("CodeAgent-01", "tok-123")

    assert bootstrap._read_saved_token("CodeAgent-01") == "tok-123"
    assert capsys.readouterr().out == ""
    if os.name != "nt":
        # 令牌文件只允许属主读写
        mode = os.stat(bootstrap._token_file("CodeAgent-01")).st_mode & 0o777
        assert mode == 0o600


def test_save_token_degrades_when_disk_fails(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))

    def broken_open(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(bootstrap.os, "open", broken_open)

    # 落盘失败只告警：注册流程仍要继续，否则 Agent 永远起不来
    bootstrap._save_token("CodeAgent-01", "tok")
    out = capsys.readouterr().out
    assert "专属令牌落盘失败" in out
    assert "read-only file system" in out


# ─── 注册 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_register_persists_issued_token(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "a-1", "name": "CodeAgent-01",
                                         "agent_token": "issued-token"})

    patch_async_client(monkeypatch, bootstrap, handler)

    data = await bootstrap._register(
        "http://platform/api/v1", {"name": "CodeAgent-01", "type": "code_agent"}
    )

    assert data["id"] == "a-1"
    # 下发的专属令牌要落盘 + 立即用于后续请求
    assert agent_server._self_token == "issued-token"
    assert bootstrap._read_saved_token("CodeAgent-01") == "issued-token"
    assert "已获取专属令牌" in capsys.readouterr().out
    assert str(seen[0].url) == "http://platform/api/v1/agents"


@pytest.mark.asyncio
async def test_register_reuses_saved_token(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))
    bootstrap._save_token("CodeAgent-01", "saved-token")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "a-1"})

    patch_async_client(monkeypatch, bootstrap, handler)

    await bootstrap._register("http://platform", {"name": "CodeAgent-01"})

    # 重启后先带上上次的专属令牌，而不是退回共享 AGENT_TOKEN
    assert seen[0].headers["X-Agent-Token"] == "saved-token"


@pytest.mark.asyncio
async def test_register_retries_after_token_revoked(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))
    bootstrap._save_token("CodeAgent-01", "stale-token")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(401, json={"detail": "agent not found"})
        return httpx.Response(200, json={"id": "a-2", "agent_token": "fresh"})

    patch_async_client(monkeypatch, bootstrap, handler)

    data = await bootstrap._register("http://platform", {"name": "CodeAgent-01"})

    assert data["id"] == "a-2"
    # 第二次必须不带旧令牌，否则会一直 401
    assert "X-Agent-Token" not in seen[1].headers
    assert bootstrap._read_saved_token("CodeAgent-01") == "fresh"


@pytest.mark.asyncio
async def test_register_propagates_http_error(monkeypatch):
    patch_async_client(
        monkeypatch, bootstrap, _queue_handler([httpx.Response(500, text="boom")])
    )

    with pytest.raises(httpx.HTTPStatusError):
        await bootstrap._register("http://platform", {"name": "A"})


@pytest.mark.asyncio
async def test_register_without_issued_token_keeps_shared_auth(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_TOKEN", "shared")
    patch_async_client(
        monkeypatch, bootstrap, _queue_handler([httpx.Response(200, json={"id": "a"})])
    )

    await bootstrap._register("http://platform", {"name": "CodeAgent-01"})

    assert agent_server._self_token == ""
    assert bootstrap._read_saved_token("CodeAgent-01") == ""


# ─── 心跳 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_heartbeat_uses_interval_when_healthy(monkeypatch):
    delays = _fast_sleep(monkeypatch, stop_after=2)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    patch_async_client(monkeypatch, bootstrap, handler)
    monkeypatch.setenv("AGENT_RUNTIME_VERSION", "9.9.9")

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-1", 30)

    assert delays == [30, 30]
    heartbeat = seen[0]
    assert str(heartbeat.url) == "http://platform/agents/a-1/heartbeat"
    assert json.loads(heartbeat.content) == {"runtime_version": "9.9.9"}


@pytest.mark.asyncio
async def test_heartbeat_runtime_version_default(monkeypatch):
    _fast_sleep(monkeypatch, stop_after=1)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    patch_async_client(monkeypatch, bootstrap, handler)
    monkeypatch.delenv("AGENT_RUNTIME_VERSION", raising=False)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-1", 30)

    assert json.loads(seen[0].content) == {"runtime_version": "1.0.0"}


@pytest.mark.asyncio
async def test_heartbeat_reregisters_when_agent_vanished(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_STATE_DIR", str(tmp_path))
    delays = _fast_sleep(monkeypatch, stop_after=2)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/heartbeat"):
            return httpx.Response(404, json={"detail": "gone"})
        return httpx.Response(200, json={"id": "a-new", "agent_token": "t"})

    patch_async_client(monkeypatch, bootstrap, handler)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-old", 10)

    out = capsys.readouterr().out
    assert "HTTP 404，重新注册" in out
    assert "已重新注册，agent_id=a-new" in out
    # 重注册成功后立即恢复正常间隔
    assert delays == [10, 10]


@pytest.mark.asyncio
async def test_heartbeat_backs_off_and_reports_recovery(monkeypatch, capsys):
    delays = _fast_sleep(monkeypatch, stop_after=4)
    codes = [500, 500, 200, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(codes.pop(0), json={})

    patch_async_client(monkeypatch, bootstrap, handler)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-1", 10)

    out = capsys.readouterr().out
    assert "连续失败 1 次" in out
    assert "连续失败 2 次" in out
    assert "已恢复" in out
    # 指数退避 10 → 20，恢复后回到 10
    assert delays == [10, 20, 10, 10]


@pytest.mark.asyncio
async def test_heartbeat_backoff_is_capped(monkeypatch, capsys):
    delays = _fast_sleep(monkeypatch, stop_after=6)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={})

    patch_async_client(monkeypatch, bootstrap, handler)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-1", 100)

    # 最长 5 分钟：100,200,400,800→300,300,300
    assert delays == [100, 200, 300, 300, 300, 300]


@pytest.mark.asyncio
async def test_heartbeat_treats_network_error_as_failure(monkeypatch, capsys):
    delays = _fast_sleep(monkeypatch, stop_after=2)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={})

    patch_async_client(monkeypatch, bootstrap, handler)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-1", 10)

    out = capsys.readouterr().out
    assert "connection refused" in out
    assert delays == [10, 10]


@pytest.mark.asyncio
async def test_heartbeat_registration_failure_keeps_old_id(monkeypatch, capsys):
    delays = _fast_sleep(monkeypatch, stop_after=2)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/heartbeat"):
            return httpx.Response(401, json={})
        return httpx.Response(500, text="register down")

    patch_async_client(monkeypatch, bootstrap, handler)

    with pytest.raises(_StopLoop):
        await bootstrap._heartbeat_loop("http://platform", {"name": "A"}, "a-old", 10)

    out = capsys.readouterr().out
    assert "重新注册失败" in out
    # 重注册失败也要退避，不能立刻重试打爆平台
    assert delays == [10, 20]


# ─── 启动编排 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_wires_server_register_and_heartbeat(monkeypatch, capsys):
    started: list[tuple] = []
    registered: list[tuple] = []
    heartbeats: list[tuple] = []

    monkeypatch.setattr(
        bootstrap, "run_agent_server",
        lambda agent_type, agent_name, port: started.append((agent_type, agent_name, port)),
    )

    async def fake_register(platform_url, payload):
        registered.append((platform_url, payload))
        return {"id": "a-1", "name": payload["name"]}

    async def fake_heartbeat(platform_url, payload, agent_id, interval):
        heartbeats.append((platform_url, agent_id, interval))

    monkeypatch.setattr(bootstrap, "_register", fake_register)
    monkeypatch.setattr(bootstrap, "_heartbeat_loop", fake_heartbeat)

    async def fast_sleep(_delay):
        # 让出一次控制权：端口监听是通过 asyncio.to_thread 起的后台任务
        await asyncio.sleep(0)

    _patch_bootstrap_asyncio(monkeypatch, fast_sleep)
    monkeypatch.setenv("PLATFORM_URL", "http://platform/api/v1/")
    monkeypatch.setenv("AGENT_PORT", "9999")
    monkeypatch.setenv("IACP_HEARTBEAT_INTERVAL", "7")
    monkeypatch.setenv("AGENT_ENDPOINT", "http://10.0.0.5:9999")

    await bootstrap._run(_spec())

    # 端口监听在后台线程里起，不阻塞注册
    assert started == [("code_agent", "CodeAgent-01", 9999)]
    platform_url, payload = registered[0]
    assert platform_url == "http://platform/api/v1"
    assert payload == {
        "name": "CodeAgent-01",
        "type": "code_agent",
        "model": "",
        "api_format": "openai_chat",
        "api_key": "",
        "capabilities": [{"name": "code_generation"}],
        "description": "代码生成",
        "endpoint": "http://10.0.0.5:9999",
    }
    # Agent 侧不再接收模型密钥，api_key/model 恒为空
    assert heartbeats == [("http://platform/api/v1", "a-1", 7)]
    assert "Starting on port 9999" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_run_defaults_come_from_spec(monkeypatch):
    registered: list[dict] = []

    monkeypatch.setattr(bootstrap, "run_agent_server", lambda *args: None)

    async def fake_register(platform_url, payload):
        registered.append(payload)
        return {"id": "a-1", "name": payload["name"]}

    async def fake_heartbeat(*args):
        return None

    async def fast_sleep(_delay):
        await asyncio.sleep(0)

    monkeypatch.setattr(bootstrap, "_register", fake_register)
    monkeypatch.setattr(bootstrap, "_heartbeat_loop", fake_heartbeat)
    _patch_bootstrap_asyncio(monkeypatch, fast_sleep)
    for key in ("PLATFORM_URL", "AGENT_NAME", "AGENT_TYPE", "AGENT_PORT",
                "AGENT_ENDPOINT", "IACP_HEARTBEAT_INTERVAL"):
        monkeypatch.delenv(key, raising=False)

    await bootstrap._run(_spec())

    assert registered[0]["endpoint"] == "http://localhost:8001"
    assert registered[0]["name"] == "CodeAgent-01"


@pytest.mark.asyncio
async def test_register_until_ready_retries_until_success(monkeypatch):
    """注册失败不再让进程退出，而是按 2s/4s… 退避重试到成功。

    旧行为是抛 SystemExit(1)：HTTP 服务已经在后台线程起来了，主协程退出后
    解释器仍等该线程跑满 300s，进程既不死也不再注册，平台侧心跳永久停住。
    """
    attempts = {"n": 0}

    async def flaky(platform_url, payload):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("平台不可达")
        return {"id": "a-1", "name": payload["name"]}

    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(bootstrap, "_register", flaky)
    _patch_bootstrap_asyncio(monkeypatch, fake_sleep)

    data = await bootstrap._register_until_ready(
        "http://platform", {"name": "CodeAgent-01"}, "CodeAgent-01"
    )

    assert data["id"] == "a-1"
    assert attempts["n"] == 3
    assert sleeps == [2, 4], "退避序列必须是 2s 起、翻倍递增"


def test_run_agent_swallows_keyboard_interrupt(monkeypatch):
    async def interrupted(_spec):
        raise KeyboardInterrupt

    monkeypatch.setattr(bootstrap, "_run", interrupted)

    # Ctrl+C 是正常退出方式，不能打印堆栈
    bootstrap.run_agent(_spec())


@pytest.mark.asyncio
async def test_server_task_done_callback_reports_crash(capsys):
    """后台 HTTP 服务线程异常退出时必须打印原因，否则 Agent 静默假活。"""

    async def boom():
        raise RuntimeError("port in use")

    task = asyncio.create_task(boom())
    bootstrap._BACKGROUND_TASKS.add(task)
    task.add_done_callback(bootstrap._on_server_task_done)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    out = capsys.readouterr().out
    assert "后台 HTTP 服务异常退出" in out and "port in use" in out
    assert task not in bootstrap._BACKGROUND_TASKS


@pytest.mark.asyncio
async def test_server_task_done_callback_ignores_cancel(capsys):
    task = asyncio.create_task(asyncio.sleep(30))
    bootstrap._BACKGROUND_TASKS.add(task)
    task.add_done_callback(bootstrap._on_server_task_done)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert "后台 HTTP 服务异常退出" not in capsys.readouterr().out
    assert task not in bootstrap._BACKGROUND_TASKS
