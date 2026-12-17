"""``shared.agent_server`` 的 HTTP 服务层：IaO 信封鉴权、任务执行 / 取消、
SSE 流式推送、群协商发言、CrewAI 文档流水线与错误映射。

全部通过 ASGI 传输直连应用（不监听端口），模型与 CrewAI 均打桩。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types

import httpx
import pytest
from shared import agent_server as srv


def _envelope(**overrides) -> dict:
    base = {
        "msg_id": "m-1",
        "session_id": "s-1",
        "sender_id": "orchestrator",
        "receiver_id": "code_agent",
        "performative": "REQUEST",
        "content": {"description": "写个用户服务", "language": "python"},
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    base.update(overrides)
    return base


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    )


def _sse_events(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        name = ""
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]
        events.append((name, json.loads(data)))
    return events


# ─── 应用装配 ────────────────────────────────────────────────────────


def _cors_origins(app) -> list[str]:
    for middleware in app.user_middleware:
        kwargs = getattr(middleware, "kwargs", None) or {}
        if "allow_origins" in kwargs:
            return kwargs["allow_origins"]
    raise AssertionError("应用中不存在 CORSMiddleware")


def test_create_agent_app_reads_cors_env(monkeypatch):
    monkeypatch.setenv("AGENT_CORS_ORIGINS", " https://a.example.com , ,https://b.example.com")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    assert _cors_origins(app) == ["https://a.example.com", "https://b.example.com"]


def test_create_agent_app_cors_defaults(monkeypatch):
    monkeypatch.delenv("AGENT_CORS_ORIGINS", raising=False)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    assert _cors_origins(app) == ["http://localhost:5173", "http://127.0.0.1:5173"]


@pytest.mark.asyncio
async def test_health_reports_identity():
    app = srv.create_agent_app("doc_agent", "DocAgent-01")

    async with _client(app) as client:
        resp = await client.get("/health")

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "agent": "DocAgent-01", "type": "doc_agent"}


# ─── 任务面鉴权 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_task_rejects_missing_and_wrong_token(monkeypatch):
    monkeypatch.delenv("AGENT_TASK_TOKEN", raising=False)
    srv.set_self_token("secret-token")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        missing = await client.post("/task", json=_envelope())
        wrong = await client.post(
            "/task", json=_envelope(), headers={"X-Agent-Token": "nope"}
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "invalid agent token"


@pytest.mark.asyncio
async def test_task_accepts_env_task_token(monkeypatch):
    async def fake_llm(messages, **kwargs):
        return "print(1)"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    monkeypatch.setenv("AGENT_TASK_TOKEN", "task-token")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post(
            "/task", json=_envelope(), headers={"X-Agent-Token": "task-token"}
        )

    assert resp.status_code == 200
    assert resp.json()["performative"] == "INFORM"


@pytest.mark.asyncio
async def test_task_requires_token_when_bound_to_public_interface(monkeypatch):
    monkeypatch.delenv("AGENT_TASK_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_HOST", "0.0.0.0")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    # 未配令牌又对外监听时必须 fail-closed，否则任何人都能烧掉 LLM 额度
    assert resp.status_code == 503
    assert "AGENT_TASK_TOKEN" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_task_allows_loopback_without_token(monkeypatch):
    async def fake_llm(messages, **kwargs):
        return "print(1)"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    monkeypatch.delenv("AGENT_TASK_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_HOST", "127.0.0.1")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    assert resp.status_code == 200


# ─── /task 非流式 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_task_returns_inform_with_parsed_result(monkeypatch):
    seen: list[list[dict]] = []

    async def fake_llm(messages, temperature=0.3, override_config=None, tools=None, proxy=None):
        seen.append(messages)
        return "```python\nprint('hi')\n```"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    body = resp.json()
    assert body["performative"] == "INFORM"
    assert body["content"]["result"] == {"code": "print('hi')", "language": "python"}
    assert body["in_reply_to"] == "m-1"
    # 信封里的 description 要进 prompt，否则模型不知道要写什么
    assert "写个用户服务" in seen[0][0]["content"]
    assert seen[0][1] == {"role": "user", "content": "请执行: 写个用户服务"}


@pytest.mark.asyncio
async def test_task_injects_skills_prompt_and_framework(monkeypatch):
    seen: list[list[dict]] = []

    async def fake_llm(messages, **kwargs):
        seen.append(messages)
        return "x"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")
    envelope = _envelope(
        content={
            "description": "写接口",
            "language": "typescript",
            "framework": "react",
            "_skills": "【技能】使用 hooks",
        }
    )

    async with _client(app) as client:
        await client.post("/task", json=envelope)

    system_prompt = seen[0][0]["content"]
    assert system_prompt.startswith("【技能】使用 hooks\n")
    # 语言 + 框架同时进约束，代码围栏标签跟随语言
    assert "typescript + react" in system_prompt
    assert "```ts " in system_prompt or "```ts\n" in system_prompt


@pytest.mark.asyncio
async def test_task_maps_failure_to_reject_without_leaking_details(monkeypatch, capsys):
    async def boom(messages, **kwargs):
        raise RuntimeError("upstream secret=abc123 timeout")

    monkeypatch.setattr(srv, "_call_llm", boom)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    body = resp.json()
    assert body["performative"] == "REJECT"
    # 上游细节只留在 Agent 本地日志
    assert body["content"] == {"error": "agent task timeout", "code": "timeout"}
    err = capsys.readouterr().err
    assert "[CodeAgent-01] task failed: RuntimeError" in err
    assert "Traceback" in err


@pytest.mark.asyncio
async def test_task_times_out(monkeypatch):
    async def slow(messages, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(srv, "_call_llm", slow)
    monkeypatch.setenv("AGENT_TASK_TIMEOUT_SECONDS", "1")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    body = resp.json()
    assert body["performative"] == "REJECT"
    assert body["content"] == {"error": "agent task timeout"}


@pytest.mark.asyncio
async def test_task_reports_cancellation(monkeypatch):
    async def cancelled(messages, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(srv, "_call_llm", cancelled)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    body = resp.json()
    assert body["performative"] == "REJECT"
    assert body["content"] == {"error": "agent task cancelled"}
    # 收尾必须把在跑任务表清干净，否则同一 session 重试会命中僵尸任务
    assert srv._active_task_runs == {}


@pytest.mark.asyncio
async def test_task_uses_envelope_model_config_and_proxy(monkeypatch):
    calls: list[dict] = []

    async def fake_llm(messages, temperature=0.3, override_config=None, tools=None, proxy=None):
        calls.append({"override": override_config, "proxy": proxy})
        return "ok"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")
    envelope = _envelope(
        content={
            "description": "x",
            "model_config": {"api_key": "sk-1", "model": "gpt-4o", "provider": "openai"},
            "model_proxy": {"token": "tok", "model": "gpt-4o-mini"},
        }
    )

    async with _client(app) as client:
        await client.post("/task", json=envelope)

    assert calls[0]["override"] == {
        "provider": "openai",
        "api_key": "sk-1",
        "base_url": "",
        "model": "gpt-4o",
        "api_format": srv.OPENAI_COMPATIBLE,
    }
    assert calls[0]["proxy"] == {"token": "tok", "model": "gpt-4o-mini"}


@pytest.mark.asyncio
async def test_task_ignores_incomplete_model_config(monkeypatch):
    calls: list[dict] = []

    async def fake_llm(messages, temperature=0.3, override_config=None, tools=None, proxy=None):
        calls.append({"override": override_config, "proxy": proxy})
        return "ok"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")
    # 只有 model 没有 key（或反之）都不算有效配置，必须回退 Agent 本地配置
    envelope = _envelope(
        content={
            "description": "x",
            "model_config": {"model": "gpt-4o"},
            "model_proxy": {"token": "tok"},
        }
    )

    async with _client(app) as client:
        await client.post("/task", json=envelope)

    assert calls[0] == {"override": None, "proxy": None}


# ─── /cancel ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cancel_without_key_is_noop():
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/cancel", json={})

    assert resp.json() == {"cancelled": False, "task_id": ""}


@pytest.mark.asyncio
async def test_cancel_unknown_key_reports_not_cancelled():
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/cancel", json={"task_id": "missing"})

    assert resp.json() == {"cancelled": False, "task_id": "missing"}


@pytest.mark.asyncio
async def test_cancel_stops_running_task_and_signals_event():
    srv.set_self_token("tok")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async def _hang():
        await asyncio.sleep(30)

    task = asyncio.create_task(_hang())
    event = asyncio.Event()
    srv._active_task_runs["s-9"] = task
    srv._cancel_events["s-9"] = event

    async with _client(app) as client:
        resp = await client.post(
            "/cancel",
            json={"session_id": "s-9"},
            headers={"X-Agent-Token": "tok"},
        )

    assert resp.json() == {"cancelled": True, "task_id": "s-9"}
    assert event.is_set(), "SSE 路径靠 cancel_event 提前结束，必须置位"
    await asyncio.sleep(0)
    assert task.cancelled()
    assert srv._active_task_runs == {}


@pytest.mark.asyncio
async def test_cancel_done_task_reports_false():
    srv.set_self_token("tok")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async def _quick():
        return 1

    task = asyncio.create_task(_quick())
    await task
    srv._active_task_runs["s-done"] = task

    async with _client(app) as client:
        resp = await client.post(
            "/cancel", json={"task_id": "s-done"}, headers={"X-Agent-Token": "tok"}
        )

    assert resp.json() == {"cancelled": False, "task_id": "s-done"}


# ─── /task/stream ────────────────────────────────────────────────────

def _stream_script(parts, error=None, delay=None):
    async def gen(messages, temperature=0.3, override_config=None, proxy=None):
        if delay:
            await asyncio.sleep(delay)
        for part in parts:
            yield part
        if error is not None:
            raise error

    return gen


@pytest.mark.asyncio
async def test_stream_flushes_deltas_and_final_result(monkeypatch):
    monkeypatch.setattr(
        srv, "_call_llm_stream", _stream_script(["a" * 100, "尾巴"])
    )
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    events = _sse_events(resp.text)
    names = [name for name, _ in events]
    assert names == ["delta", "delta", "result"]
    # 满 80 字符先推一次，剩余不足 80 的在收尾时补推，内容不丢不重
    assert events[0][1]["text"] == "a" * 100
    assert events[1][1]["text"] == "尾巴"
    assert events[2][1]["performative"] == "INFORM"
    assert events[2][1]["content"]["result"] == {"code": "a" * 100 + "尾巴", "language": "python"}


@pytest.mark.asyncio
async def test_stream_emits_error_event_with_safe_mapping(monkeypatch):
    monkeypatch.setattr(
        srv, "_call_llm_stream", _stream_script(["部分"], error=RuntimeError("client disconnected"))
    )
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    events = _sse_events(resp.text)
    # 不足 80 字符的增量还在缓冲区里：失败时直接丢弃，结果判定只看 result/error 信封
    assert [name for name, _ in events] == ["error"]
    assert events[0][1]["performative"] == "REJECT"
    assert events[0][1]["content"] == {
        "error": "client disconnected",
        "code": "client_disconnected",
    }


@pytest.mark.asyncio
async def test_stream_reports_failure_when_stream_stalls(monkeypatch):
    monkeypatch.setattr(srv, "_call_llm_stream", _stream_script(["x"], delay=5))
    monkeypatch.setenv("AGENT_TASK_TIMEOUT_SECONDS", "1")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    events = _sse_events(resp.text)
    assert events[-1][0] == "error"
    # wait_for 抛出的 TimeoutError 消息为空，_safe_task_error 只能给通用失败码；
    # 只有"剩余预算已耗尽"的硬超时才会明确报 timeout。
    assert events[-1][1]["content"] == {"error": "agent task failed", "code": "task_failed"}


@pytest.mark.asyncio
async def test_stream_aborts_when_client_disconnects(monkeypatch):
    from starlette.requests import Request

    monkeypatch.setattr(
        srv, "_call_llm_stream", _stream_script(["x"])
    )

    async def _disconnected(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", _disconnected)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    events = _sse_events(resp.text)
    # 客户端已经断开时立刻收尾，避免继续烧模型额度
    assert events[-1][1]["content"] == {
        "error": "client disconnected",
        "code": "client_disconnected",
    }


@pytest.mark.asyncio
async def test_stream_uses_crewai_result_when_available(monkeypatch):
    async def fake_crewai(envelope, agent_type, override_config=None):
        return "# 最终文档"

    monkeypatch.setattr(srv, "_maybe_crewai_document", fake_crewai)
    app = srv.create_agent_app("doc_agent", "DocAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    events = _sse_events(resp.text)
    assert [name for name, _ in events] == ["result"]
    assert events[0][1]["content"]["result"] == {"documentation": "# 最终文档"}


@pytest.mark.asyncio
async def test_stream_requires_token(monkeypatch):
    srv.set_self_token("tok")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task/stream", json=_envelope())

    assert resp.status_code == 401


# ─── /group/speak ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_group_speak_returns_parsed_stance(monkeypatch):
    seen: list[dict] = []

    async def fake_llm(messages, temperature=0.3, override_config=None, tools=None, proxy=None):
        seen.append({"messages": messages, "temperature": temperature, "proxy": proxy})
        return '{"action": "join", "text": "我来", "claims": [{"node_id": "n1"}]}'

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")
    payload = {
        "session_id": "s-1",
        "phase": "assess",
        "profile": {"type": "code_agent", "capabilities": ["code_generation"]},
        "task": "写服务",
        "model_proxy": {"token": "tok", "model": "m"},
        "speak_timeout": 30,
    }

    async with _client(app) as client:
        resp = await client.post("/group/speak", json=payload)

    assert resp.json() == {
        "action": "join",
        "text": "我来",
        "claims": [{"node_id": "n1"}],
        "yields": [],
        "error": "",
    }
    assert seen[0]["temperature"] == 0.2, "群协商需要更确定性的表态"
    assert seen[0]["proxy"] == {"token": "tok", "model": "m"}


@pytest.mark.asyncio
async def test_group_speak_degrades_to_silent_on_failure(monkeypatch):
    async def boom(messages, **kwargs):
        raise ValueError("bad model reply")

    monkeypatch.setattr(srv, "_call_llm", boom)
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/group/speak", json={"phase": "confirm"})

    body = resp.json()
    assert body["action"] == "silent"
    assert body["error"] == "phase=confirm ValueError"
    assert body["claims"] == []


@pytest.mark.asyncio
async def test_group_speak_requires_token(monkeypatch):
    srv.set_self_token("tok")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/group/speak", json={})

    assert resp.status_code == 401


# ─── 内部工具函数 ────────────────────────────────────────────────────


def test_safe_task_error_maps_known_failures():
    assert srv._safe_task_error(RuntimeError("read timeout"))["code"] == "timeout"
    assert srv._safe_task_error(RuntimeError("cancelled by peer"))["code"] == "cancelled"
    assert srv._safe_task_error(RuntimeError("client disconnected"))["code"] == "client_disconnected"
    assert srv._safe_task_error(KeyError("x")) == {
        "error": "agent task failed",
        "code": "task_failed",
    }


def test_log_task_failure_keeps_stack_local(capsys):
    try:
        raise ValueError("内部错误")
    except ValueError as exc:
        srv._log_task_failure("CodeAgent-01", exc)

    err = capsys.readouterr().err
    assert "[CodeAgent-01] task failed: ValueError: 内部错误" in err
    # 必须带堆栈，否则线上只剩一行 type: message，无从定位
    assert "Traceback (most recent call last)" in err


@pytest.mark.asyncio
async def test_task_timeout_env_ignores_invalid_value(monkeypatch):
    async def fake_llm(messages, **kwargs):
        return "print(1)"

    monkeypatch.setattr(srv, "_call_llm", fake_llm)
    monkeypatch.setenv("AGENT_TASK_TIMEOUT_SECONDS", "not-a-number")
    app = srv.create_agent_app("code_agent", "CodeAgent-01")

    async with _client(app) as client:
        resp = await client.post("/task", json=_envelope())

    # 非法超时配置不能把 Agent 打成 500：_task_timeout 回退 300s，请求正常完成
    assert resp.status_code == 200
    assert resp.json()["performative"] == "INFORM"


@pytest.mark.asyncio
async def test_await_with_cancel_returns_result():
    async def work():
        return "done"

    got = await srv._await_with_cancel(work(), 5, asyncio.Event())

    assert got == "done"


@pytest.mark.asyncio
async def test_await_with_cancel_raises_on_timeout():
    async def work():
        await asyncio.sleep(5)

    with pytest.raises(RuntimeError, match="agent task timeout"):
        await srv._await_with_cancel(work(), 0.01, asyncio.Event())


@pytest.mark.asyncio
async def test_await_with_cancel_raises_on_cancel_event():
    async def work():
        await asyncio.sleep(5)

    event = asyncio.Event()
    event.set()

    with pytest.raises(RuntimeError, match="agent task cancelled"):
        await srv._await_with_cancel(work(), 5, event)


# ─── CrewAI 文档流水线 ───────────────────────────────────────────────


def test_crewai_enabled_flag_parsing(monkeypatch):
    for value in ("1", "true", "YES", " True "):
        monkeypatch.setenv("PRO_CREWAI_ENABLED", value)
        assert srv._crewai_enabled() is True

    for value in ("", "0", "no"):
        monkeypatch.setenv("PRO_CREWAI_ENABLED", value)
        assert srv._crewai_enabled() is False


def test_crewai_llm_kwargs_prefers_proxy(monkeypatch):
    monkeypatch.setenv("PLATFORM_URL", "http://backend:8000/api/v1")

    kwargs = srv._crewai_llm_kwargs(
        {"api_key": "vendor-key", "model": "gpt-4o"},
        {"token": "task-token", "model": "gpt-4o-mini"},
    )

    # 代理模式：厂商密钥不出后端，api_key 就是短期任务令牌
    assert kwargs == {
        "model": "openai/gpt-4o-mini",
        "api_key": "task-token",
        "temperature": 0.3,
        "base_url": "http://backend:8000/api/v1/llm/v1",
    }


def test_crewai_llm_kwargs_prefixes_model_by_api_format():
    openai_kwargs = srv._crewai_llm_kwargs(
        {"api_key": "k", "model": "gpt-4o", "base_url": "https://x",
         "api_format": srv.OPENAI_COMPATIBLE},
        None,
    )
    anthropic_kwargs = srv._crewai_llm_kwargs(
        {"api_key": "k", "model": "claude-3", "api_format": srv.ANTHROPIC_MESSAGES},
        None,
    )
    already_prefixed = srv._crewai_llm_kwargs(
        {"api_key": "k", "model": "openai/gpt-4o", "api_format": srv.OPENAI_COMPATIBLE},
        None,
    )

    assert openai_kwargs == {
        "model": "openai/gpt-4o",
        "api_key": "k",
        "temperature": 0.3,
        "base_url": "https://x",
    }
    assert anthropic_kwargs == {"model": "anthropic/claude-3", "api_key": "k", "temperature": 0.3}
    assert already_prefixed["model"] == "openai/gpt-4o"


def test_crewai_llm_kwargs_returns_none_without_credentials():
    assert srv._crewai_llm_kwargs(None, None) is None
    assert srv._crewai_llm_kwargs({"api_key": "", "model": "m"}, None) is None


def _install_fake_crewai(monkeypatch, record, kickoff="最终文档", fail_first_llm=False):
    module = types.ModuleType("crewai")

    class LLM:
        def __init__(self, **kwargs):
            if fail_first_llm and not record.get("retried"):
                record["retried"] = True
                raise TypeError("unexpected keyword argument 'temperature'")
            record["llm"] = kwargs

    class Agent:
        def __init__(self, **kwargs):
            record.setdefault("agents", []).append(kwargs)

    class Task:
        def __init__(self, **kwargs):
            record.setdefault("tasks", []).append(kwargs)

    class Crew:
        def __init__(self, **kwargs):
            record["crew"] = kwargs

        def kickoff(self):
            if isinstance(kickoff, Exception):
                raise kickoff
            return types.SimpleNamespace(raw=kickoff)

    class Process:
        sequential = "sequential"

    module.LLM = LLM
    module.Agent = Agent
    module.Task = Task
    module.Crew = Crew
    module.Process = Process
    monkeypatch.setitem(sys.modules, "crewai", module)
    return module


def test_crewai_document_returns_none_when_package_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "crewai", None)

    assert srv._crewai_document_raw("d", "c", "x") is None


def test_crewai_document_runs_four_stage_pipeline(monkeypatch):
    record: dict = {}
    _install_fake_crewai(monkeypatch, record)

    raw = srv._crewai_document_raw(
        "写文档", "用户意图", "依赖输出",
        model_config={"api_key": "sk", "model": "gpt-4o"},
    )

    assert raw == "最终文档"
    # 提纲 → 正文 → 审查 → 修订，四个阶段一个都不能少
    assert len(record["tasks"]) == 4
    assert len(record["agents"]) == 3
    assert "写文档" in record["tasks"][0]["description"]
    assert record["llm"]["model"] == "openai/gpt-4o"


def test_crewai_document_falls_back_when_llm_rejects_temperature(monkeypatch):
    record: dict = {}
    _install_fake_crewai(monkeypatch, record, fail_first_llm=True)

    raw = srv._crewai_document_raw(
        "d", "c", "x",
        model_config={"api_key": "sk", "model": "m", "base_url": "https://vendor"},
    )

    assert raw == "最终文档"
    # 旧版 CrewAI 的 LLM 不接受 temperature / base_url：必须降级到 api_base 重试
    assert record["llm"] == {"model": "openai/m", "api_key": "sk", "api_base": "https://vendor"}


def test_crewai_document_returns_none_and_prints_on_failure(monkeypatch, capsys):
    record: dict = {}
    _install_fake_crewai(monkeypatch, record, kickoff=RuntimeError("rate limited"))

    assert srv._crewai_document_raw(
        "d", "c", "x", model_config={"api_key": "sk", "model": "m"}
    ) is None
    assert "CrewAI 流水线失败" in capsys.readouterr().out


def test_crewai_document_returns_none_without_model_config(monkeypatch):
    record: dict = {}
    _install_fake_crewai(monkeypatch, record)
    # 本地 .env 也没配可用凭据（有 key 无 model 的残缺配置同样不可用）
    monkeypatch.setattr(srv, "_llm_config", {"api_key": "", "model": ""})

    assert srv._crewai_document_raw("d", "c", "x") is None


@pytest.mark.asyncio
async def test_maybe_crewai_skips_non_doc_and_non_pro(monkeypatch):
    async def fail(*args, **kwargs):
        raise AssertionError("不应进入 CrewAI 流水线")

    monkeypatch.setattr(srv, "_crewai_document_raw", fail)

    assert await srv._maybe_crewai_document(srv.IoAEnvelope(**_envelope()), "code_agent") is None
    assert await srv._maybe_crewai_document(
        srv.IoAEnvelope(**_envelope(content={"runtime_profile": "standard"})), "doc_agent"
    ) is None


@pytest.mark.asyncio
async def test_maybe_crewai_respects_switch(monkeypatch):
    async def fail(*args, **kwargs):
        raise AssertionError("开关关闭时不应进入 CrewAI 流水线")

    monkeypatch.setattr(srv, "_crewai_document_raw", fail)
    monkeypatch.delenv("PRO_CREWAI_ENABLED", raising=False)

    envelope = srv.IoAEnvelope(**_envelope(content={"runtime_profile": "pro"}))
    assert await srv._maybe_crewai_document(envelope, "doc_agent") is None


@pytest.mark.asyncio
async def test_maybe_crewai_runs_in_dedicated_executor(monkeypatch):
    seen: list[tuple] = []

    def fake_raw(description, task_context, dependency_context, model_config, proxy):
        seen.append((description, task_context, dependency_context, model_config, proxy))
        return "# 文档"

    monkeypatch.setattr(srv, "_crewai_document_raw", fake_raw)
    envelope = srv.IoAEnvelope(
        **_envelope(
            content={
                "runtime_profile": "pro",
                "pro_crewai_enabled": True,
                "description": "写 README",
                "task_context": "意图",
                "context": "依赖",
                "model_proxy": {"token": 123, "model": "gpt-4o"},
            }
        )
    )

    result = await srv._maybe_crewai_document(envelope, "doc_agent")

    assert result == "# 文档"
    # 代理令牌统一转成字符串：信封里可能是 JSON 数字/对象
    assert seen[0] == (
        "写 README", "意图", "依赖", None, {"token": "123", "model": "gpt-4o"}
    )


@pytest.mark.asyncio
async def test_maybe_crewai_uses_env_switch(monkeypatch):
    monkeypatch.setenv("PRO_CREWAI_ENABLED", "true")
    monkeypatch.setattr(srv, "_crewai_document_raw", lambda *a, **k: "# env 文档")
    envelope = srv.IoAEnvelope(
        **_envelope(content={"runtime_profile": "pro", "model_proxy": {"token": "t"}})
    )

    assert await srv._maybe_crewai_document(envelope, "doc_agent") == "# env 文档"


def test_run_agent_server_binds_configured_host(monkeypatch):
    captured: dict = {}

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(srv.uvicorn, "run", fake_run)
    monkeypatch.setenv("AGENT_HOST", "0.0.0.0")

    srv.run_agent_server("code_agent", "CodeAgent-01", 8099)

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8099
    assert captured["app"].title == "IACP CodeAgent-01"


def test_run_agent_server_defaults_to_loopback(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(srv.uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))
    monkeypatch.setenv("AGENT_HOST", "   ")

    srv.run_agent_server("code_agent", "CodeAgent-01", 8099)

    assert captured["host"] == "127.0.0.1"
