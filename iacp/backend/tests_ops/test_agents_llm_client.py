"""``shared.agent_server`` 的模型客户端层：配置解析、代理调用、OpenAI/Anthropic
两种协议、流式增量与工具调用归一化。

打桩边界：模拟厂商 SDK（``openai.AsyncOpenAI``）与 HTTP（httpx.MockTransport），
不发起任何真实网络请求。
"""
from __future__ import annotations

import json

import httpx
import pytest
from helpers import patch_async_client
from shared import agent_server as srv

# ─── 模型配置 ────────────────────────────────────────────────────────


def test_load_config_reads_provider_specific_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "DeepSeek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-x")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DEEPSEEK_API_FORMAT", "anthropic_messages")

    cfg = srv._load_agent_model_config()

    # provider 必须小写归一，否则 {PROVIDER}_API_KEY 查不到
    assert cfg["provider"] == "deepseek"
    assert cfg["api_key"] == "sk-x"
    assert cfg["model"] == "deepseek-chat"
    assert cfg["base_url"] == "https://api.deepseek.com"
    assert cfg["api_format"] == "anthropic_messages"


def test_load_config_defaults_to_openai_format(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-y")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.delenv("OPENAI_API_FORMAT", raising=False)

    cfg = srv._load_agent_model_config()

    assert cfg["api_format"] == srv.OPENAI_COMPATIBLE
    assert cfg["base_url"] == ""


def test_load_config_reports_incomplete_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-y")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    with pytest.raises(RuntimeError) as err:
        srv._load_agent_model_config()

    # 报错要指出缺哪一项，否则运维只能猜
    assert "OPENAI_MODEL=未设置" in str(err.value)
    assert "OPENAI_API_KEY=已设置" in str(err.value)


def test_load_config_requires_provider(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)

    with pytest.raises(RuntimeError, match="LLM_PROVIDER 未设置"):
        srv._load_agent_model_config()


def test_get_llm_client_builds_openai_client_once(monkeypatch):
    created: list[dict] = []

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr("openai.AsyncOpenAI", _FakeAsyncOpenAI)
    monkeypatch.setattr(
        srv,
        "_load_agent_model_config",
        lambda: {
            "provider": "openai",
            "api_key": "sk-a",
            "base_url": "https://x/v1",
            "model": "m",
            "api_format": srv.OPENAI_COMPATIBLE,
        },
    )

    first = srv._get_llm_client()
    second = srv._get_llm_client()

    assert first is second, "client 必须缓存，避免每次请求新建连接池"
    assert created == [{"api_key": "sk-a", "base_url": "https://x/v1"}]


def test_get_llm_client_returns_none_for_anthropic(monkeypatch):
    monkeypatch.setattr(
        srv,
        "_load_agent_model_config",
        lambda: {
            "provider": "anthropic",
            "api_key": "k",
            "base_url": "https://api.anthropic.com",
            "model": "claude",
            "api_format": srv.ANTHROPIC_MESSAGES,
        },
    )

    # 非 OpenAI 协议走 httpx，不缓存 SDK client
    assert srv._get_llm_client() is None
    assert srv._llm_config["model"] == "claude"


# ─── OpenAI 兼容客户端缓存 ───────────────────────────────────────────


def test_openai_client_cache_reuses_by_key_and_base_url(monkeypatch):
    created: list[dict] = []

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr("openai.AsyncOpenAI", _FakeAsyncOpenAI)

    a = srv._get_or_create_openai_client("sk-1", "https://a")
    again = srv._get_or_create_openai_client("sk-1", "https://a")
    other_key = srv._get_or_create_openai_client("sk-2", "https://a")
    no_base = srv._get_or_create_openai_client("sk-1", "")

    assert a is again
    assert a is not other_key, "不同 key 必须各自建 client"
    assert a is not no_base, "base_url 不同不能共用"
    assert created == [
        {"api_key": "sk-1", "base_url": "https://a"},
        {"api_key": "sk-2", "base_url": "https://a"},
        {"api_key": "sk-1"},
    ]


# ─── 代理调用 ────────────────────────────────────────────────────────


def _proxy_handler(status=200, payload=None, record=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(request)
        return httpx.Response(status, json=payload)

    return handler


@pytest.mark.asyncio
async def test_proxy_call_posts_messages_with_task_token(monkeypatch):
    seen: list[httpx.Request] = []
    monkeypatch.setenv("PLATFORM_URL", "http://backend:8000/api/v1/")
    patch_async_client(
        monkeypatch, srv, _proxy_handler(200, {"content": "文档正文"}, seen)
    )

    text = await srv._call_llm_via_proxy(
        [{"role": "user", "content": "hi"}], {"token": "task-token"}, 0.2
    )

    assert text == "文档正文"
    request = seen[0]
    assert str(request.url) == "http://backend:8000/api/v1/llm/chat"
    assert request.headers["X-Agent-Task-Token"] == "task-token"
    body = json.loads(request.content)
    # 代理请求体只带消息，不含厂商密钥
    assert body == {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.2}


@pytest.mark.asyncio
async def test_proxy_call_rejects_empty_token():
    with pytest.raises(RuntimeError, match="缺少后端 LLM 代理令牌"):
        await srv._call_llm_via_proxy([], {"token": "  "})


@pytest.mark.asyncio
async def test_proxy_call_maps_http_error(monkeypatch):
    patch_async_client(
        monkeypatch, srv, _proxy_handler(502, {"detail": "upstream boom"})
    )

    with pytest.raises(RuntimeError, match="LLM 代理返回 502"):
        await srv._call_llm_via_proxy([], {"token": "t"})


@pytest.mark.asyncio
async def test_proxy_call_rejects_blank_content(monkeypatch):
    patch_async_client(monkeypatch, srv, _proxy_handler(200, {"content": "   "}))

    with pytest.raises(RuntimeError, match="LLM 代理返回空内容"):
        await srv._call_llm_via_proxy([], {"token": "t"})


def test_platform_url_defaults_and_strips(monkeypatch):
    monkeypatch.delenv("PLATFORM_URL", raising=False)
    assert srv._platform_url() == "http://localhost:8000/api/v1"

    monkeypatch.setenv("PLATFORM_URL", "   ")
    assert srv._platform_url() == "http://localhost:8000/api/v1"

    monkeypatch.setenv("PLATFORM_URL", "https://iacp.example.com/api/v1/")
    assert srv._platform_url() == "https://iacp.example.com/api/v1"


# ─── 工具调用归一化 ──────────────────────────────────────────────────


class _Fn:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, id_, name, arguments):
        self.id = id_
        self.function = _Fn(name, arguments)


class _Msg:
    def __init__(self, tool_calls=None, content="正文"):
        self.tool_calls = tool_calls
        self.content = content


def test_normalize_tool_calls_parses_arguments_object():
    calls = srv._normalize_openai_tool_calls(
        _Msg([_ToolCall("c1", "read_file", '{"path": "a.py"}')])
    )

    assert calls == [{"id": "c1", "name": "read_file", "arguments": {"path": "a.py"}}]


def test_normalize_tool_calls_falls_back_to_empty_arguments():
    calls = srv._normalize_openai_tool_calls(
        _Msg(
            [
                _ToolCall(None, None, ""),          # 无参数
                _ToolCall("c2", "f", "not-json"),   # 非法 JSON
                _ToolCall("c3", "g", "[1, 2]"),      # 合法 JSON 但不是对象
            ]
        )
    )

    # 形状非法时给空 dict：让上层按"没传参数"处理，而不是抛解析异常
    assert [c["arguments"] for c in calls] == [{}, {}, {}]
    assert calls[0]["id"] == ""
    assert calls[0]["name"] == ""


def test_normalize_tool_calls_without_calls():
    assert srv._normalize_openai_tool_calls(_Msg(None)) == []


# ─── OpenAI 协议 ─────────────────────────────────────────────────────


class _Completions:
    def __init__(self, result, record):
        self._result = result
        self._record = record

    async def create(self, **kwargs):
        self._record.append(kwargs)
        return self._result


class _FakeOpenAI:
    def __init__(self, result, record):
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Completions(result, record)


def _openai_response(content="生成结果", tool_calls=None, finish_reason="stop"):
    message = _Msg(tool_calls, content)
    choice = type("Choice", (), {"message": message, "finish_reason": finish_reason})()
    return type("Resp", (), {"choices": [choice]})()


@pytest.mark.asyncio
async def test_openai_call_returns_text(monkeypatch):
    record: list[dict] = []
    fake = _FakeOpenAI(_openai_response(), record)
    monkeypatch.setattr(srv, "_get_or_create_openai_client", lambda key, base: fake)
    monkeypatch.setenv("LLM_MAX_TOKENS", "1024")

    text = await srv._call_openai_compatible(
        {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.OPENAI_COMPATIBLE},
        [{"role": "user", "content": "hi"}],
        0.1,
    )

    assert text == "生成结果"
    assert record[0]["max_tokens"] == 1024
    assert "tools" not in record[0]


@pytest.mark.asyncio
async def test_openai_call_with_tools_returns_normalized_dict(monkeypatch):
    record: list[dict] = []
    fake = _FakeOpenAI(
        _openai_response("思考中", [_ToolCall("c1", "run", '{"a": 1}')], "tool_calls"),
        record,
    )
    monkeypatch.setattr(srv, "_get_or_create_openai_client", lambda key, base: fake)
    tools = [{"type": "function", "function": {"name": "run"}}]

    result = await srv._call_openai_compatible(
        {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.OPENAI_COMPATIBLE},
        [{"role": "user", "content": "hi"}],
        0.1,
        tools=tools,
    )

    assert record[0]["tools"] == tools
    assert result["content"] == "思考中"
    assert result["finish_reason"] == "tool_calls"
    assert result["tool_calls"] == [{"id": "c1", "name": "run", "arguments": {"a": 1}}]


@pytest.mark.asyncio
async def test_openai_call_returns_empty_content_when_none(monkeypatch):
    fake = _FakeOpenAI(_openai_response(None), [])
    monkeypatch.setattr(srv, "_get_or_create_openai_client", lambda key, base: fake)

    result = await srv._call_openai_compatible(
        {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.OPENAI_COMPATIBLE},
        [],
        0.1,
        tools=[{"type": "function", "function": {"name": "run"}}],
    )

    # 纯工具调用时正文是 None，契约要求空串而不是 null
    assert result["content"] == ""
    assert result["tool_calls"] == []


# ─── Anthropic 协议 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_anthropic_requires_base_url():
    with pytest.raises(ValueError, match="需要配置 base_url"):
        await srv._call_anthropic(
            {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.ANTHROPIC_MESSAGES},
            [],
            0.1,
        )


@pytest.mark.asyncio
async def test_anthropic_moves_system_prompt_out_of_messages(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "第一段"},
                    {"type": "thinking", "text": "忽略我"},
                    {"type": "text", "text": "第二段"},
                ],
                "stop_reason": "end_turn",
            },
        )

    patch_async_client(monkeypatch, srv, handler)

    text = await srv._call_anthropic(
        {"api_key": "k", "base_url": "https://api.anthropic.com/", "model": "claude",
         "api_format": srv.ANTHROPIC_MESSAGES},
        [
            {"role": "system", "content": "系统提示"},
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "回答"},
            {"role": "tool", "content": "被丢弃"},
        ],
        0.2,
    )

    assert text == "第一段第二段"
    body = json.loads(seen[0].content)
    assert body["system"] == "系统提示"
    assert body["messages"] == [
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "回答"},
    ]
    assert str(seen[0].url) == "https://api.anthropic.com/v1/messages"
    assert seen[0].headers["x-api-key"] == "k"


@pytest.mark.asyncio
async def test_anthropic_translates_tools_and_normalizes_tool_use(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "准备调用"},
                    {"type": "tool_use", "id": "tu1", "name": "write", "input": {"p": "a"}},
                    {"type": "tool_use", "name": "noinput"},
                ],
                "stop_reason": "tool_use",
            },
        )

    patch_async_client(monkeypatch, srv, handler)

    result = await srv._call_anthropic(
        {"api_key": "k", "base_url": "https://api.anthropic.com", "model": "claude",
         "api_format": srv.ANTHROPIC_MESSAGES},
        [{"role": "user", "content": "问题"}],
        0.2,
        tools=[{"type": "function", "function": {"name": "write", "parameters": {"type": "object"}}}],
    )

    body = json.loads(seen[0].content)
    assert body["tools"] == [
        {"name": "write", "description": "", "input_schema": {"type": "object"}}
    ]
    assert result["content"] == "准备调用"
    assert result["finish_reason"] == "tool_use"
    assert result["tool_calls"] == [
        {"id": "tu1", "name": "write", "arguments": {"p": "a"}},
        {"id": "", "name": "noinput", "arguments": {}},
    ]


# ─── 流式 ────────────────────────────────────────────────────────────


class _Chunk:
    def __init__(self, content, choices=True):
        delta = type("Delta", (), {"content": content})()
        self.choices = [type("Choice", (), {"delta": delta})()] if choices else []


class _AsyncStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __aiter__(self):
        async def gen():
            for chunk in self._chunks:
                yield chunk

        return gen()


@pytest.mark.asyncio
async def test_openai_stream_yields_text_and_skips_empty_chunks(monkeypatch):
    record: list[dict] = []
    fake = _FakeOpenAI(
        _AsyncStream([_Chunk(None, choices=False), _Chunk("Hello"), _Chunk(None), _Chunk(" world")]),
        record,
    )
    monkeypatch.setattr(srv, "_get_or_create_openai_client", lambda key, base: fake)

    parts = [
        part
        async for part in srv._stream_openai_compatible(
            {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.OPENAI_COMPATIBLE},
            [],
            0.3,
        )
    ]

    assert parts == ["Hello", " world"]
    assert record[0]["stream"] is True


@pytest.mark.asyncio
async def test_openai_stream_raises_when_model_returns_nothing(monkeypatch):
    fake = _FakeOpenAI(_AsyncStream([_Chunk(None), _Chunk("", choices=False)]), [])
    monkeypatch.setattr(srv, "_get_or_create_openai_client", lambda key, base: fake)

    with pytest.raises(RuntimeError, match="LLM 流式响应为空"):
        async for _ in srv._stream_openai_compatible(
            {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.OPENAI_COMPATIBLE},
            [],
            0.3,
        ):
            pass


_ANTHROPIC_SSE = (
    "event: message_start\n"
    'data: {"type": "message_start"}\n'
    "\n"
    "event: content_block_delta\n"
    'data: {"type": "content_block_delta", "delta": {"text": "你好"}}\n'
    "\n"
    "event: ping\n"
    "data: not-json\n"
    "\n"
    'data: {"type": "content_block_delta", "delta": {"text": "，世界"}}\n'
    "\n"
    "event: message_stop\n"
    'data: {"type": "message_stop"}\n'
)


@pytest.mark.asyncio
async def test_anthropic_stream_parses_sse_events(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_ANTHROPIC_SSE)

    patch_async_client(monkeypatch, srv, handler)

    parts = [
        part
        async for part in srv._stream_anthropic(
            {"api_key": "k", "base_url": "https://api.anthropic.com", "model": "claude",
             "api_format": srv.ANTHROPIC_MESSAGES},
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "q"}],
            0.3,
        )
    ]

    # 非法 JSON 的事件被跳过，正文按出现顺序拼接
    assert parts == ["你好", "，世界"]


@pytest.mark.asyncio
async def test_anthropic_stream_surfaces_error_event(monkeypatch):
    body = 'event: error\ndata: {"type": "error", "error": {"message": "overloaded"}}\n\n'

    patch_async_client(monkeypatch, srv, lambda request: httpx.Response(200, text=body))

    with pytest.raises(RuntimeError, match="Anthropic 流式错误"):
        async for _ in srv._stream_anthropic(
            {"api_key": "k", "base_url": "https://api.anthropic.com", "model": "claude",
             "api_format": srv.ANTHROPIC_MESSAGES},
            [],
            0.3,
        ):
            pass


@pytest.mark.asyncio
async def test_anthropic_stream_reads_trailing_event_without_blank_line(monkeypatch):
    body = 'data: {"type": "content_block_delta", "delta": {"text": "尾部"}}'

    patch_async_client(monkeypatch, srv, lambda request: httpx.Response(200, text=body))

    parts = [
        part
        async for part in srv._stream_anthropic(
            {"api_key": "k", "base_url": "https://api.anthropic.com", "model": "claude",
             "api_format": srv.ANTHROPIC_MESSAGES},
            [],
            0.3,
        )
    ]

    assert parts == ["尾部"]


@pytest.mark.asyncio
async def test_anthropic_stream_requires_base_url_and_reports_empty(monkeypatch):
    with pytest.raises(ValueError, match="需要配置 base_url"):
        async for _ in srv._stream_anthropic(
            {"api_key": "k", "base_url": "", "model": "m", "api_format": srv.ANTHROPIC_MESSAGES},
            [],
            0.3,
        ):
            pass

    patch_async_client(
        monkeypatch,
        srv,
        lambda request: httpx.Response(200, text="event: message_stop\ndata: {}\n\n"),
    )
    with pytest.raises(RuntimeError, match="LLM 流式响应为空"):
        async for _ in srv._stream_anthropic(
            {"api_key": "k", "base_url": "https://a", "model": "m",
             "api_format": srv.ANTHROPIC_MESSAGES},
            [],
            0.3,
        ):
            pass


# ─── 统一入口 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_call_llm_uses_proxy_first_and_drops_tool_details(monkeypatch):
    async def fake_proxy(messages, proxy, temperature=0.3):
        return "代理结果"

    monkeypatch.setattr(srv, "_call_llm_via_proxy", fake_proxy)

    text = await srv._call_llm([{"role": "user", "content": "hi"}],
                               proxy={"token": "t"})
    with_tools = await srv._call_llm(
        [], proxy={"token": "t"}, tools=[{"type": "function", "function": {"name": "f"}}]
    )

    assert text == "代理结果"
    # 代理协议没有工具通道：带 tools 时返回"无工具调用"的归一化形状，契约不破
    assert with_tools == {"content": "代理结果", "tool_calls": [], "finish_reason": "stop"}


@pytest.mark.asyncio
async def test_call_llm_prefers_override_config(monkeypatch):
    async def fake_openai(cfg, messages, temperature, tools=None):
        return f"openai:{cfg['model']}"

    monkeypatch.setattr(srv, "_call_openai_compatible", fake_openai)

    result = await srv._call_llm(
        [], override_config={"api_key": "k", "model": "pro-model",
                             "api_format": srv.OPENAI_COMPATIBLE}
    )

    assert result == "openai:pro-model"


@pytest.mark.asyncio
async def test_call_llm_falls_back_to_env_config_and_dispatches_formats(monkeypatch):
    async def fake_openai(cfg, messages, temperature, tools=None):
        return "openai"

    async def fake_anthropic(cfg, messages, temperature, tools=None):
        return "anthropic"

    monkeypatch.setattr(srv, "_call_openai_compatible", fake_openai)
    monkeypatch.setattr(srv, "_call_anthropic", fake_anthropic)

    monkeypatch.setattr(srv, "_llm_config", None)
    monkeypatch.setattr(
        srv,
        "_load_agent_model_config",
        lambda: {"provider": "openai", "api_key": "k", "base_url": "", "model": "m",
                 "api_format": srv.OPENAI_COMPATIBLE},
    )
    assert await srv._call_llm([]) == "openai"

    monkeypatch.setattr(
        srv,
        "_llm_config",
        {"provider": "anthropic", "api_key": "k", "base_url": "https://a", "model": "c",
         "api_format": srv.ANTHROPIC_MESSAGES},
    )
    assert await srv._call_llm([]) == "anthropic"


@pytest.mark.asyncio
async def test_call_llm_rejects_unknown_api_format(monkeypatch):
    monkeypatch.setattr(
        srv, "_llm_config",
        {"provider": "x", "api_key": "k", "base_url": "", "model": "m", "api_format": "grpc"},
    )

    with pytest.raises(ValueError, match="不支持的 API 格式"):
        await srv._call_llm([])


@pytest.mark.asyncio
async def test_call_llm_stream_dispatches_and_supports_proxy(monkeypatch):
    async def fake_proxy(messages, proxy, temperature=0.3):
        return "整段文本"

    monkeypatch.setattr(srv, "_call_llm_via_proxy", fake_proxy)
    parts = [p async for p in srv._call_llm_stream([], proxy={"token": "t"})]
    assert parts == ["整段文本"]

    async def fake_stream(cfg, messages, temperature):
        yield "a"
        yield "b"

    monkeypatch.setattr(srv, "_stream_openai_compatible", fake_stream)
    monkeypatch.setattr(
        srv, "_llm_config",
        {"provider": "openai", "api_key": "k", "base_url": "", "model": "m",
         "api_format": srv.OPENAI_COMPATIBLE},
    )
    assert [p async for p in srv._call_llm_stream([])] == ["a", "b"]

    async def fake_anthropic_stream(cfg, messages, temperature):
        yield "c"

    monkeypatch.setattr(srv, "_stream_anthropic", fake_anthropic_stream)
    monkeypatch.setattr(
        srv, "_llm_config",
        {"provider": "anthropic", "api_key": "k", "base_url": "https://a", "model": "m",
         "api_format": srv.ANTHROPIC_MESSAGES},
    )
    assert [p async for p in srv._call_llm_stream([])] == ["c"]


@pytest.mark.asyncio
async def test_call_llm_stream_rejects_unknown_format(monkeypatch):
    monkeypatch.setattr(
        srv, "_llm_config",
        {"provider": "x", "api_key": "k", "base_url": "", "model": "m", "api_format": "grpc"},
    )

    with pytest.raises(ValueError, match="不支持的 API 格式"):
        async for _ in srv._call_llm_stream([]):
            pass
