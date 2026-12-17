"""Agent 侧 CrewAI 在"代理模式"下是否真的可达。

背景：Agent 不持有厂商密钥，模型调用统一由后端转发。CrewAI 底层是 litellm，
只认标准 OpenAI 协议，而后端的 ``/llm/chat`` 是自定的简化协议
（``{messages}`` → ``{content}``），CrewAI 用它构造不出 LLM。于是 Agent 侧
有一句 ``if model_proxy.token: return None``，Doc Agent 的四阶段流水线在
生产形态下**一次都不会执行**，外部只看到"文档照常生成"。

这组测试盯三件事：
1. 后端补的 OpenAI 兼容壳返回的是不是标准结构（litellm 解析不了就等于没补）；
2. Agent 侧代理模式下的 LLM 参数是否指向那层壳，且 api_key 就是任务令牌；
3. 开关关掉时是否仍然老实回退（不能因为"现在能跑了"就无视开关）。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


def _load_agent_server():
    path = Path(__file__).resolve().parents[2] / "agents" / "shared" / "agent_server.py"
    spec = importlib.util.spec_from_file_location("agent_server_crewai_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ─── 后端：OpenAI 兼容壳 ────────────────────────────────────────────


def _fake_db():
    return None


@pytest.fixture
def llm_proxy(monkeypatch):
    from app.api.v1 import llm_proxy as module

    async def _no_rate_limit(agent_id: str) -> None:
        return None

    async def _registered(_db, owner_id=None):
        # owner_id 是"只用本人配置"的收紧参数，桩函数需要接受它
        return SimpleNamespace(model="mock-chat", provider="custom")

    async def _completion(_config, messages, temperature=0.3, profile="flash", **_kwargs):
        # usage_sink 是成本计量新增的旁路参数，桩函数接受即可
        return f"echo:{messages[-1]['content']}"

    monkeypatch.setattr(module, "_enforce_rate_limit", _no_rate_limit)
    monkeypatch.setattr(module, "resolve_registered_agent_config", _registered)
    monkeypatch.setattr(module, "chat_completion_with_config", _completion)
    return module


@pytest.mark.asyncio
async def test_openai_compat_endpoint_returns_openai_shape(llm_proxy):
    """返回体必须是 litellm 认得的 chat.completion 结构，不是 ``{content}``。"""
    token = llm_proxy.create_agent_llm_token("task-1", "agent-1", 60)
    body = llm_proxy.OpenAICompatRequest(
        model="mock-chat",
        messages=[{"role": "user", "content": "写一段文档"}],
        temperature=0.2,
    )
    result = await llm_proxy.agent_chat_completions(
        body,
        authorization=f"Bearer {token}",
        x_agent_task_token="",
        db=_fake_db(),
    )

    assert result["object"] == "chat.completion"
    assert result["model"] == "mock-chat"
    assert result["choices"][0]["index"] == 0
    assert result["choices"][0]["message"] == {
        "role": "assistant",
        "content": "echo:写一段文档",
    }
    assert result["choices"][0]["finish_reason"] == "stop"
    assert "usage" in result
    # 能被客户端按 JSON 解析（litellm 拿到的是 HTTP 响应体）
    json.dumps(result)


@pytest.mark.asyncio
async def test_openai_compat_accepts_x_agent_task_token_header(llm_proxy):
    """平台自己的客户端用 X-Agent-Task-Token，也一样要能进。"""
    token = llm_proxy.create_agent_llm_token("task-2", "agent-2", 60)
    body = llm_proxy.OpenAICompatRequest(messages=[{"role": "user", "content": "hi"}])
    result = await llm_proxy.agent_chat_completions(
        body, authorization="", x_agent_task_token=token, db=_fake_db()
    )
    assert result["choices"][0]["message"]["content"] == "echo:hi"


@pytest.mark.asyncio
async def test_openai_compat_rejects_missing_token(llm_proxy):
    body = llm_proxy.OpenAICompatRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(HTTPException) as exc:
        await llm_proxy.agent_chat_completions(
            body, authorization="", x_agent_task_token="", db=_fake_db()
        )
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_openai_compat_rejects_stream_and_tools(llm_proxy):
    """流式与工具调用不转发：假装成功会让调用方以为工具真的被用上了。"""
    token = llm_proxy.create_agent_llm_token("task-3", "agent-3", 60)

    streaming = llm_proxy.OpenAICompatRequest(
        messages=[{"role": "user", "content": "hi"}], stream=True
    )
    with pytest.raises(HTTPException) as exc:
        await llm_proxy.agent_chat_completions(
            streaming, authorization=f"Bearer {token}", x_agent_task_token="", db=_fake_db()
        )
    assert exc.value.status_code == 400

    with_tools = llm_proxy.OpenAICompatRequest(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "f"}}],
    )
    with pytest.raises(HTTPException) as exc:
        await llm_proxy.agent_chat_completions(
            with_tools, authorization=f"Bearer {token}", x_agent_task_token="", db=_fake_db()
        )
    assert exc.value.status_code == 400
    assert "tools" in str(exc.value.detail)


def test_openai_compat_enforces_message_budget(llm_proxy, monkeypatch):
    """两个入口共用同一套消息上限，避免只在新端点上留个口子。"""
    from app.config import settings

    monkeypatch.setattr(settings, "agent_llm_proxy_max_messages", 2)
    with pytest.raises(ValueError):
        llm_proxy.OpenAICompatRequest(
            messages=[{"role": "user", "content": str(i)} for i in range(3)]
        )
    with pytest.raises(ValueError):
        llm_proxy.ChatRequest(
            messages=[{"role": "user", "content": str(i)} for i in range(3)]
        )


# ─── Agent 侧：代理模式下的 LLM 构造 ────────────────────────────────


def test_crewai_llm_kwargs_point_at_backend_openai_compat(monkeypatch):
    module = _load_agent_server()
    monkeypatch.setenv("PLATFORM_URL", "http://iacp-api:8000/api/v1")

    kwargs = module._crewai_llm_kwargs(None, {"token": "tok-123", "model": "mock-chat"})

    assert kwargs["base_url"] == "http://iacp-api:8000/api/v1/llm/v1"
    assert kwargs["api_key"] == "tok-123"  # 任务令牌，不是厂商密钥
    assert kwargs["model"] == "openai/mock-chat"
    assert "temperature" in kwargs


def test_crewai_llm_kwargs_fall_back_to_local_config(monkeypatch):
    module = _load_agent_server()
    cfg = {
        "api_key": "sk-local",
        "model": "gpt-4o-mini",
        "base_url": "https://api.example.com/v1",
        "api_format": "openai_chat",
    }
    kwargs = module._crewai_llm_kwargs(cfg, None)
    assert kwargs["model"] == "openai/gpt-4o-mini"
    assert kwargs["base_url"] == "https://api.example.com/v1"
    assert module._crewai_llm_kwargs(None, None) is None


@pytest.mark.asyncio
async def test_maybe_crewai_document_runs_in_proxy_mode(monkeypatch):
    """代理模式必须真的进 CrewAI，而且把令牌传下去 —— 这正是该代理路径最容易变成死分支的地方。"""
    module = _load_agent_server()
    seen: dict = {}

    def _fake_raw(description, task_context, dependency_context, model_config=None, proxy=None):
        seen.update(
            description=description, proxy=proxy, model_config=model_config
        )
        return "# 文档\n正文"

    monkeypatch.setattr(module, "_crewai_document_raw", _fake_raw)
    envelope = SimpleNamespace(
        content={
            "runtime_profile": "pro",
            "pro_crewai_enabled": True,
            "model_proxy": {"token": "tok-abc", "model": "mock-chat"},
            "description": "写接口文档",
            "task_context": "FastAPI",
            "context": "依赖上下文",
        }
    )

    result = await module._maybe_crewai_document(envelope, "doc_agent", None)

    assert result == "# 文档\n正文"
    assert seen["proxy"] == {"token": "tok-abc", "model": "mock-chat"}
    assert seen["description"] == "写接口文档"


@pytest.mark.asyncio
async def test_maybe_crewai_document_respects_disabled_flag(monkeypatch):
    """开关关掉时不许"顺手"跑 CrewAI：否则关开关只是关了个注释。"""
    module = _load_agent_server()
    called = {"n": 0}

    def _fake_raw(*args, **kwargs):
        called["n"] += 1
        return "x"

    monkeypatch.setattr(module, "_crewai_document_raw", _fake_raw)
    monkeypatch.delenv("PRO_CREWAI_ENABLED", raising=False)
    envelope = SimpleNamespace(
        content={
            "runtime_profile": "pro",
            "pro_crewai_enabled": False,
            "model_proxy": {"token": "tok", "model": "m"},
        }
    )
    assert await module._maybe_crewai_document(envelope, "doc_agent") is None
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_maybe_crewai_document_only_for_pro_doc_agent(monkeypatch):
    """CrewAI 只服务 Pro 档 doc 任务，别把其他 Agent 的单次调用也拖进四阶段流水线。"""
    module = _load_agent_server()
    monkeypatch.setattr(
        module, "_crewai_document_raw", lambda *a, **k: pytest.fail("不该被调用")
    )
    content = {
        "runtime_profile": "pro",
        "pro_crewai_enabled": True,
        "model_proxy": {"token": "tok", "model": "m"},
    }
    assert await module._maybe_crewai_document(SimpleNamespace(content=content), "code_agent") is None
    flash = dict(content, runtime_profile="flash")
    assert await module._maybe_crewai_document(SimpleNamespace(content=flash), "doc_agent") is None


def test_auth_middleware_lets_llm_proxy_paths_through():
    """中间件必须放行 /api/v1/llm/*，否则 litellm 的 Bearer 任务令牌被判成
    无效 access token（401 invalid_token_type），框架层只看到"认证失败"。

    这条不是理论风险：集群里第一次跑探针就是两个 401 ——
    「无效的 Token 类型」「无效的 Token」，CrewAI 静默回退单次调用。
    """
    from app.core.auth_middleware import _is_agent_self_service

    assert _is_agent_self_service("/api/v1/llm/v1/chat/completions", "POST")
    assert _is_agent_self_service("/api/v1/llm/chat", "POST")
    # 其他路径仍然要过会话鉴权，别把这层放行扩成后门
    assert not _is_agent_self_service("/api/v1/llm/chat", "GET")
    assert not _is_agent_self_service("/api/v1/tasks", "POST")


@pytest.mark.asyncio
async def test_middleware_order_lets_task_token_through_with_bearer_header():
    """判定顺序才是关键：先放行、后解 Bearer。

    只测 ``_is_agent_self_service`` 返回 True 是不够的 —— 上一版的放行检查
    写在"没有 Token"的分支里，而 litellm 一定会带
    ``Authorization: Bearer <任务令牌>``，于是先被当 access token 校验、
    回 401，放行分支永远走不到。这个用例发真实请求穿中间件。
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.v1 import llm_proxy
    from app.core.auth_middleware import BearerAuthMiddleware

    app = FastAPI()
    app.add_middleware(BearerAuthMiddleware)

    @app.post("/api/v1/llm/probe")
    async def _probe() -> dict:  # pragma: no cover - 只为穿过中间件
        return {"ok": True}

    token = llm_proxy.create_agent_llm_token("task", "agent", 60)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        allowed = await client.post(
            "/api/v1/llm/probe", headers={"Authorization": f"Bearer {token}"}
        )
        blocked = await client.post(
            "/api/v1/tasks", headers={"Authorization": f"Bearer {token}"}
        )

    assert allowed.status_code == 200, allowed.text
    assert blocked.status_code == 401, "任务令牌不能当通用会话令牌用"
