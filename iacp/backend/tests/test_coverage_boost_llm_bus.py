"""覆盖率补充：LLM 客户端与 Pro 事件总线的主干路径。

所有外部依赖（OpenAI SDK、httpx、Redis、Kafka、数据库）都用替身，
不发起真实网络请求，也不读写真实中间件。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from types import SimpleNamespace

import httpx
import pytest

from app.core import llm_client, observability
from app.core.llm_client import ApiFormat, ModelConfig
from app.pro import bus

# ─── 通用替身 ────────────────────────────────────────────────────────

def _config(
    api_format=ApiFormat.OPENAI_CHAT,
    *,
    agent_id: str = "",
    model: str = "test-model",
    base_url: str = "https://llm.example.com/v1",
    fallbacks: list | None = None,
) -> ModelConfig:
    return ModelConfig(
        provider="custom",
        api_key="sk-test",
        base_url=base_url,
        model=model,
        api_format=api_format,
        agent_id=agent_id,
        fallbacks=fallbacks or [],
    )


class _FakeCompletions:
    """模拟 client.chat.completions：create 返回固定对象并记录参数。"""

    def __init__(self, result):
        self._result = result
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._result


class _FakeOpenAIClient:
    def __init__(self, result):
        self.completions = _FakeCompletions(result)
        self.chat = SimpleNamespace(completions=self.completions)


class _AsyncStream:
    """可被 async for 迭代的假流。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


def _chunk(content, *, choices=True):
    if not choices:
        return SimpleNamespace(choices=[])
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=content))]
    )


def _openai_message(content, finish_reason="stop"):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ]
    )


def _disable_signing(monkeypatch) -> None:
    """关闭事件签名（模拟开发环境默认配置）。"""
    monkeypatch.setattr(bus.settings, "event_signing_key", "")
    monkeypatch.setattr(bus.settings, "agent_task_token", "")
    monkeypatch.setattr(bus.settings, "environment", "development")


# ─── _chat_openai ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_chat_openai_returns_content_and_passes_limits(monkeypatch):
    client = _FakeOpenAIClient(_openai_message("你好"))
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda cfg: client)
    monkeypatch.setenv("LLM_MAX_TOKENS", "123")

    text = await llm_client._chat_openai(_config(), [{"role": "user", "content": "hi"}], 0.5)

    assert text == "你好"
    kwargs = client.completions.calls[0]
    assert kwargs["model"] == "test-model"
    assert kwargs["temperature"] == 0.5
    assert kwargs["max_tokens"] == 123


@pytest.mark.asyncio
async def test_chat_openai_rejects_empty_choices(monkeypatch):
    client = _FakeOpenAIClient(SimpleNamespace(choices=[]))
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda cfg: client)

    with pytest.raises(RuntimeError, match="未返回任何候选结果"):
        await llm_client._chat_openai(_config(), [], 0.3)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "   "])
async def test_chat_openai_reports_finish_reason_for_blank_content(monkeypatch, content):
    client = _FakeOpenAIClient(_openai_message(content, finish_reason="length"))
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda cfg: client)

    with pytest.raises(RuntimeError, match="finish_reason=length"):
        await llm_client._chat_openai(_config(), [], 0.3)


# ─── _stream_openai ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stream_openai_yields_deltas_and_skips_empty_choices(monkeypatch):
    chunks = [
        _chunk(None, choices=False),
        _chunk("你"),
        _chunk(""),
        _chunk("好"),
    ]
    client = _FakeOpenAIClient(_AsyncStream(chunks))
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda cfg: client)
    monkeypatch.setenv("LLM_MAX_TOKENS", "99")

    produced = [
        delta
        async for delta in llm_client._stream_openai(_config(), [], 0.2)
    ]

    assert produced == ["你", "好"]
    kwargs = client.completions.calls[0]
    assert kwargs["stream"] is True
    assert kwargs["max_tokens"] == 99


@pytest.mark.asyncio
async def test_stream_openai_rejects_empty_stream(monkeypatch):
    client = _FakeOpenAIClient(_AsyncStream([_chunk(None, choices=False)]))
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda cfg: client)

    with pytest.raises(RuntimeError, match="流式响应为空"):
        async for _ in llm_client._stream_openai(_config(), [], 0.2):
            pass


# ─── httpx 替身 ──────────────────────────────────────────────────────

class _FakeHTTPResponse:
    def __init__(self, payload=None, *, lines=None, error: Exception | None = None):
        self._payload = payload
        self._lines = list(lines or [])
        self._error = error

    def raise_for_status(self):
        if self._error is not None:
            raise self._error

    def json(self):
        return self._payload

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamContext:
    def __init__(self, resp: _FakeHTTPResponse):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc_info):
        return False


def _make_httpx_client(
    payload=None,
    *,
    post_error: Exception | None = None,
    stream_lines=None,
    stream_error: Exception | None = None,
):
    """生成一个只实现 AsyncClient 用法的假类，并记录调用参数。"""

    class _Client:
        instance = None

        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")
            self.posts: list[dict] = []
            self.streams: list[dict] = []
            _Client.instance = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, url, headers=None, json=None):
            self.posts.append({"url": url, "headers": headers, "json": json})
            return _FakeHTTPResponse(payload, error=post_error)

        def stream(self, method, url, headers=None, json=None):
            self.streams.append({"method": method, "url": url, "headers": headers, "json": json})
            return _FakeStreamContext(
                _FakeHTTPResponse(None, lines=stream_lines, error=stream_error)
            )

    return _Client


# ─── _chat_anthropic ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_chat_anthropic_collects_text_blocks(monkeypatch):
    payload = {
        "content": [
            {"type": "thinking", "thinking": "内部推理"},
            {"type": "text", "text": "第一段"},
            {"type": "text", "text": "第二段"},
        ],
        "stop_reason": "end_turn",
    }
    fake_client = _make_httpx_client(payload)
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "15")

    config = _config(
        ApiFormat.ANTHROPIC_MESSAGES,
        base_url="https://api.anthropic.com",
        model="claude-3",
    )
    messages = [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "用户"},
        {"role": "tool", "content": "忽略"},
    ]

    text = await llm_client._chat_anthropic(config, messages, 0.4)

    assert text == "第一段第二段"
    sent = fake_client.instance.posts[0]
    assert sent["url"] == "https://api.anthropic.com/v1/messages"
    assert sent["json"]["system"] == "系统提示"
    assert [m["role"] for m in sent["json"]["messages"]] == ["user"]
    assert sent["headers"]["x-api-key"] == "sk-test"
    assert fake_client.instance.timeout == 15.0


@pytest.mark.asyncio
async def test_chat_anthropic_keeps_v1_suffix_in_endpoint(monkeypatch):
    fake_client = _make_httpx_client(
        {"content": [{"type": "text", "text": "ok"}]}
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)

    config = _config(
        ApiFormat.ANTHROPIC_MESSAGES,
        base_url="https://proxy.example.com/v1/",
        model="claude-3",
    )
    await llm_client._chat_anthropic(config, [{"role": "user", "content": "hi"}], 0.1)

    assert fake_client.instance.posts[0]["url"] == "https://proxy.example.com/v1/messages"


@pytest.mark.asyncio
async def test_chat_anthropic_rejects_blank_content_with_stop_reason(monkeypatch):
    payload = {"content": [{"type": "text", "text": "  "}], "stop_reason": "max_tokens"}
    monkeypatch.setattr(httpx, "AsyncClient", _make_httpx_client(payload))

    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="https://api.anthropic.com")
    with pytest.raises(RuntimeError, match="stop_reason=max_tokens"):
        await llm_client._chat_anthropic(config, [], 0.1)


@pytest.mark.asyncio
async def test_chat_anthropic_propagates_http_error(monkeypatch):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    error = httpx.HTTPStatusError(
        "500 Internal Server Error",
        request=request,
        response=httpx.Response(500, request=request),
    )
    monkeypatch.setattr(httpx, "AsyncClient", _make_httpx_client(post_error=error))

    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="https://api.anthropic.com")
    with pytest.raises(httpx.HTTPStatusError):
        await llm_client._chat_anthropic(config, [], 0.1)


@pytest.mark.asyncio
async def test_chat_anthropic_requires_base_url():
    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="")
    with pytest.raises(ValueError, match="base_url"):
        await llm_client._chat_anthropic(config, [], 0.1)


# ─── _stream_anthropic ───────────────────────────────────────────────

_SSE_DELTA_LINES = [
    "event: content_block_delta",
    'data: {"type": "content_block_delta", "delta": {"text": "你"}}',
    "",
    'data: {"type": "content_block_delta", "delta": {"text": "好"}}',
    "",
    'data: {"type": "message_stop"}',
    "",
]


@pytest.mark.asyncio
async def test_stream_anthropic_yields_delta_text(monkeypatch):
    fake_client = _make_httpx_client(stream_lines=_SSE_DELTA_LINES)
    monkeypatch.setattr(httpx, "AsyncClient", fake_client)

    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="https://api.anthropic.com")
    produced = [
        delta
        async for delta in llm_client._stream_anthropic(config, [], 0.2)
    ]

    assert produced == ["你", "好"]
    sent = fake_client.instance.streams[0]
    assert sent["url"] == "https://api.anthropic.com/v1/messages"
    assert sent["json"]["stream"] is True


@pytest.mark.asyncio
async def test_stream_anthropic_raises_on_error_event(monkeypatch):
    lines = [
        'data: {"type": "error", "error": {"type": "overloaded_error"}}',
        "",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", _make_httpx_client(stream_lines=lines))

    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="https://api.anthropic.com")
    with pytest.raises(RuntimeError, match="流式错误"):
        async for _ in llm_client._stream_anthropic(config, [], 0.2):
            pass


@pytest.mark.asyncio
async def test_stream_anthropic_rejects_empty_stream(monkeypatch):
    monkeypatch.setattr(
        httpx, "AsyncClient", _make_httpx_client(stream_lines=["event: ping", ""])
    )

    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="https://api.anthropic.com")
    with pytest.raises(RuntimeError, match="流式响应为空"):
        async for _ in llm_client._stream_anthropic(config, [], 0.2):
            pass


@pytest.mark.asyncio
async def test_stream_anthropic_requires_base_url():
    config = _config(ApiFormat.ANTHROPIC_MESSAGES, base_url="")
    with pytest.raises(ValueError, match="base_url"):
        async for _ in llm_client._stream_anthropic(config, [], 0.2):
            pass


# ─── _anthropic_sse_events ───────────────────────────────────────────

class _SSEResponse:
    def __init__(self, lines):
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line


@pytest.mark.asyncio
async def test_anthropic_sse_events_flush_on_blank_line():
    lines = [
        "event: message_start",
        'data: {"type": "message_start"}',
        "",
        'data: {"type": "content_block_delta", "delta": {"text": "x"}}',
        "",
    ]
    events = [e async for e in llm_client._anthropic_sse_events(_SSEResponse(lines))]
    assert [e["type"] for e in events] == ["message_start", "content_block_delta"]


@pytest.mark.asyncio
async def test_anthropic_sse_events_joins_multiline_data_and_flushes_tail():
    lines = [
        "data: {\"a\":",
        "data: 1}",
        "",
        'data: {"type": "tail"}',
    ]
    events = [e async for e in llm_client._anthropic_sse_events(_SSEResponse(lines))]
    assert events == [{"a": 1}, {"type": "tail"}]


@pytest.mark.asyncio
async def test_anthropic_sse_events_swallows_invalid_json_and_done_marker():
    observability.reset_swallowed_counts()
    lines = [
        "data: not-json",
        "",
        "data: [DONE]",
        "",
    ]
    events = [e async for e in llm_client._anthropic_sse_events(_SSEResponse(lines))]
    assert events == []
    assert observability.swallowed_counts()[
        "app.core.llm_client:stream_sse_event"
    ] == 2


# ─── _call_once / chat_completion_with_config ────────────────────────

@pytest.mark.asyncio
async def test_call_once_pro_profile_uses_adapter(monkeypatch):
    from app.pro import llm_adapter

    async def fake_pro(config, messages, temperature):
        return SimpleNamespace(text="pro 文本")

    monkeypatch.setattr(llm_adapter, "pro_chat_completion", fake_pro)
    assert await llm_client._call_once(_config(), [], 0.1, "pro") == "pro 文本"


@pytest.mark.asyncio
async def test_call_once_dispatches_by_api_format(monkeypatch):
    calls: list[str] = []

    async def fake_openai(config, messages, temperature, *_args, **_kwargs):
        calls.append("openai")
        return "o"

    async def fake_anthropic(config, messages, temperature, *_args, **_kwargs):
        calls.append("anthropic")
        return "a"

    monkeypatch.setattr(llm_client, "_chat_openai", fake_openai)
    monkeypatch.setattr(llm_client, "_chat_anthropic", fake_anthropic)

    assert await llm_client._call_once(_config(), [], 0.1, "flash") == "o"
    assert await llm_client._call_once(
        _config(ApiFormat.ANTHROPIC_MESSAGES), [], 0.1, "flash"
    ) == "a"
    assert calls == ["openai", "anthropic"]


@pytest.mark.asyncio
async def test_call_once_rejects_unsupported_format():
    config = _config()
    config.api_format = "weird_format"
    with pytest.raises(ValueError, match="不支持的 API 格式"):
        await llm_client._call_once(config, [], 0.1, "flash")


@pytest.mark.asyncio
async def test_chat_completion_falls_back_to_next_candidate(monkeypatch):
    primary = _config(model="primary")
    fallback = _config(model="fallback")
    primary.fallbacks = [fallback]
    attempted: list[str] = []

    async def fake_call_once(config, messages, temperature, profile, *_args, **_kwargs):
        attempted.append(config.model)
        if config.model == "primary":
            raise RuntimeError("401 invalid api key")
        return "备用成功"

    monkeypatch.setattr(llm_client, "_call_once", fake_call_once)

    result = await llm_client.chat_completion_with_config(primary, [])

    assert result == "备用成功"
    assert attempted == ["primary", "fallback"]


@pytest.mark.asyncio
async def test_chat_completion_reports_all_failures(monkeypatch):
    primary = _config(model="m1")
    primary.fallbacks = [_config(model="m2")]

    async def always_fail(config, messages, temperature, profile, *_args, **_kwargs):
        raise RuntimeError(f"{config.model} 不可用\n第二行")

    monkeypatch.setattr(llm_client, "_call_once", always_fail)

    with pytest.raises(RuntimeError) as exc_info:
        await llm_client.chat_completion_with_config(primary, [])

    message = str(exc_info.value)
    assert "2 个模型全部调用失败" in message
    # 失败摘要经过 _short_error 压成单行
    assert "m1 不可用 第二行" in message


@pytest.mark.asyncio
async def test_chat_completion_clears_bad_mark_after_success(monkeypatch):
    config = _config(agent_id="agent-1")
    llm_client._bad_agent_ids.add("agent-1")

    async def fake_call_once(config, messages, temperature, profile, *_args, **_kwargs):
        return "ok"

    monkeypatch.setattr(llm_client, "_call_once", fake_call_once)

    try:
        assert await llm_client.chat_completion_with_config(config, []) == "ok"
        assert "agent-1" not in llm_client._bad_agent_ids
    finally:
        llm_client._bad_agent_ids.discard("agent-1")


def test_short_error_collapses_whitespace_and_truncates():
    text = "a" * 200 + "\n  尾部"
    result = llm_client._short_error(RuntimeError(text))
    assert "\n" not in result
    assert len(result) == 160


@pytest.mark.asyncio
async def test_stream_with_config_dispatches_and_rejects_unknown(monkeypatch):
    async def fake_openai(config, messages, temperature):
        yield "o"

    async def fake_anthropic(config, messages, temperature):
        yield "a"

    monkeypatch.setattr(llm_client, "_stream_openai", fake_openai)
    monkeypatch.setattr(llm_client, "_stream_anthropic", fake_anthropic)

    openai_out = [
        chunk
        async for chunk in llm_client.chat_completion_stream_with_config(_config(), [])
    ]
    anthropic_out = [
        chunk
        async for chunk in llm_client.chat_completion_stream_with_config(
            _config(ApiFormat.ANTHROPIC_MESSAGES), []
        )
    ]
    assert openai_out == ["o"]
    assert anthropic_out == ["a"]

    bad = _config()
    bad.api_format = "weird_format"
    with pytest.raises(ValueError, match="不支持的 API 格式"):
        async for _ in llm_client.chat_completion_stream_with_config(bad, []):
            pass


# ─── OpenAI 客户端缓存 ───────────────────────────────────────────────

def test_openai_client_is_cached_and_reused(monkeypatch):
    created: list[dict] = []

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(llm_client, "AsyncOpenAI", _FakeAsyncOpenAI)
    monkeypatch.setattr(llm_client, "_openai_clients", {})
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "7")

    config = _config(base_url="https://llm.example.com/v1")
    first = llm_client._get_or_create_openai_client(config)
    second = llm_client._get_or_create_openai_client(config)

    assert first is second
    assert len(created) == 1
    assert created[0]["base_url"] == "https://llm.example.com/v1"
    assert created[0]["timeout"] == 7.0
    assert created[0]["max_retries"] == 2


def test_openai_client_cache_evicts_oldest(monkeypatch):
    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(llm_client, "AsyncOpenAI", _FakeAsyncOpenAI)
    monkeypatch.setattr(
        llm_client,
        "_openai_clients",
        {f"stale-{i}": object() for i in range(llm_client._MAX_CACHED_CLIENTS)},
    )

    llm_client._get_or_create_openai_client(_config())

    cache = llm_client._openai_clients
    assert len(cache) == llm_client._MAX_CACHED_CLIENTS
    assert "stale-0" not in cache


# ─── bus：签名与信封 ─────────────────────────────────────────────────

def test_signing_key_prefers_dedicated_secret_and_strips(monkeypatch):
    monkeypatch.setattr(bus.settings, "event_signing_key", "  dedicated  ")
    assert bus._signing_key() == "dedicated"


def test_signing_key_uses_agent_token_only_in_production(monkeypatch):
    monkeypatch.setattr(bus.settings, "event_signing_key", "")
    monkeypatch.setattr(bus.settings, "agent_task_token", "task-token")
    monkeypatch.setattr(bus.settings, "environment", "production")
    assert bus._signing_key() == "task-token"

    monkeypatch.setattr(bus.settings, "environment", "development")
    assert bus._signing_key() == ""


def test_sign_envelope_without_key_is_noop(monkeypatch):
    monkeypatch.setattr(bus.settings, "event_signing_key", "")
    monkeypatch.setattr(bus.settings, "agent_task_token", "")
    monkeypatch.setattr(bus.settings, "environment", "development")

    envelope = {"event_id": "e1", "payload": {"a": 1}}
    assert bus.sign_envelope(envelope) is envelope
    assert bus.verify_envelope(envelope) is True


def test_canonical_envelope_excludes_signature_and_sorts_keys():
    canonical = bus._canonical_envelope(
        {"b": 2, "signature": "old", "a": {"y": 1, "x": 2}}
    )
    assert canonical == '{"a":{"x":2,"y":1},"b":2}'


def test_make_envelope_fills_defaults_and_keeps_custom_event_id():
    envelope = bus.make_envelope(
        event_type="TaskCreated",
        aggregate_type="task",
        aggregate_id="t1",
        partition_key="t1",
        payload={"x": 1},
        event_version=2,
        event_id="evt-fixed",
    )
    assert envelope["event_id"] == "evt-fixed"
    assert envelope["event_version"] == 2
    assert envelope["payload"] == {"x": 1}
    assert envelope["occurred_at"].endswith("+00:00")


# ─── bus：模式与安全参数 ─────────────────────────────────────────────

@pytest.mark.parametrize(
    ("configured", "bootstrap", "importable", "expected"),
    [
        # 显式选 kafka 却缺 aiokafka：报错，不再静默换队列语义
        ("kafka", "", False, "RuntimeError"),
        ("redis", "localhost:9092", True, "redis"),
        ("auto", "", False, "redis"),
        ("auto", "localhost:9092", True, "kafka"),
        # auto + 已给地址 = 选了 Kafka，缺依赖同样报错
        ("auto", "localhost:9092", False, "RuntimeError"),
        # 写错取值不再被当成 redis
        ("rabbit", "", True, "RuntimeError"),
    ],
)
def test_bus_mode_matrix(monkeypatch, configured, bootstrap, importable, expected):
    monkeypatch.setattr(bus.settings, "event_bus", configured)
    monkeypatch.setattr(bus.settings, "kafka_bootstrap_servers", bootstrap)
    monkeypatch.setattr(bus, "_kafka_importable", lambda: importable)
    if expected == "RuntimeError":
        with pytest.raises(RuntimeError):
            bus.bus_mode()
        return
    assert bus.bus_mode() == expected


def test_kafka_security_kwargs_plaintext_and_sasl(monkeypatch):
    monkeypatch.setattr(bus.settings, "kafka_security_protocol", "PLAINTEXT")
    assert bus._kafka_security_kwargs() == {}

    monkeypatch.setattr(bus.settings, "kafka_security_protocol", "sasl_ssl")
    monkeypatch.setattr(bus.settings, "kafka_sasl_mechanism", "scram-sha-256")
    monkeypatch.setattr(bus.settings, "kafka_sasl_username", "user")
    monkeypatch.setattr(bus.settings, "kafka_sasl_password", "pwd")
    assert bus._kafka_security_kwargs() == {
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": "SCRAM-SHA-256",
        "sasl_plain_username": "user",
        "sasl_plain_password": "pwd",
    }


def test_default_consumer_id_uses_worker_id_or_generated(monkeypatch):
    monkeypatch.setattr(bus.settings, "worker_id", "worker-1")
    assert bus.default_consumer_id("notify") == "worker-1"

    monkeypatch.setattr(bus.settings, "worker_id", "")
    generated = bus.default_consumer_id("notify")
    assert generated.startswith("notify-")
    assert str(__import__("os").getpid()) in generated


# ─── bus：Kafka producer 生命周期 ────────────────────────────────────

class _FakeKafkaProducer:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = 0
        self.stopped = 0
        self.sent: list[tuple] = []

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def send_and_wait(self, topic, value=None, key=None):
        self.sent.append((topic, value, key))


def _install_fake_aiokafka(monkeypatch, **attrs):
    module = types.ModuleType("aiokafka")
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, "aiokafka", module)
    return module


@pytest.mark.asyncio
async def test_kafka_producer_is_singleton_and_closed(monkeypatch):
    _install_fake_aiokafka(monkeypatch, AIOKafkaProducer=_FakeKafkaProducer)
    monkeypatch.setattr(bus, "_producer", None)
    monkeypatch.setattr(bus.settings, "kafka_bootstrap_servers", "localhost:9092")
    monkeypatch.setattr(bus.settings, "kafka_security_protocol", "PLAINTEXT")

    first = await bus._get_kafka_producer()
    second = await bus._get_kafka_producer()

    assert first is second
    assert first.started == 1
    assert first.kwargs["acks"] == "all"
    assert first.kwargs["enable_idempotence"] is True

    await bus.close_bus()
    assert first.stopped == 1
    assert bus._producer is None


@pytest.mark.asyncio
async def test_close_bus_swallows_stop_failure(monkeypatch):
    class _Broken:
        async def stop(self):
            raise RuntimeError("关闭失败")

    monkeypatch.setattr(bus, "_producer", _Broken())
    observability.reset_swallowed_counts()

    await bus.close_bus()

    assert bus._producer is None
    assert observability.swallowed_counts()["app.pro.bus:close_bus"] == 1


# ─── bus：publish ────────────────────────────────────────────────────

class _FakeRedis:
    def __init__(self):
        self.xadds: list[tuple] = []
        self.acked: list[str] = []
        self.dlq: list[dict] = []
        self.fail_xadd = False

    async def xadd(self, key, fields, **kwargs):
        if self.fail_xadd:
            raise RuntimeError("redis down")
        if key.endswith(".dlq"):
            self.dlq.append(fields)
        else:
            self.xadds.append((key, fields, kwargs))

    async def xack(self, stream, group, msg_id):
        self.acked.append(msg_id)


@pytest.mark.asyncio
async def test_publish_to_redis_writes_signed_stream_entry(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(bus, "bus_mode", lambda: "redis")

    async def fake_get_redis():
        return redis

    monkeypatch.setattr(bus, "get_redis", fake_get_redis)
    monkeypatch.setattr(bus.settings, "event_signing_key", "sign-key")

    await bus.publish("task", "t1", {"event_id": "e1", "payload": {"a": 1}})

    key, fields, kwargs = redis.xadds[0]
    assert key == "iacp:bus:task"
    assert kwargs["maxlen"] == bus.settings.event_stream_maxlen
    assert kwargs["approximate"] is False
    stored = json.loads(fields["payload"])
    assert stored["signature"]
    assert bus.verify_envelope(stored)


@pytest.mark.asyncio
async def test_publish_to_kafka_sends_encoded_envelope(monkeypatch):
    producer = _FakeKafkaProducer()
    monkeypatch.setattr(bus, "bus_mode", lambda: "kafka")
    _disable_signing(monkeypatch)

    async def fake_producer():
        return producer

    monkeypatch.setattr(bus, "_get_kafka_producer", fake_producer)

    await bus.publish("task", "k1", {"event_id": "e2"})

    topic, value, key = producer.sent[0]
    assert topic == "task"
    assert key == b"k1"
    assert json.loads(value.decode("utf-8"))["event_id"] == "e2"


@pytest.mark.asyncio
async def test_publish_wraps_backend_failure(monkeypatch):
    redis = _FakeRedis()
    redis.fail_xadd = True
    monkeypatch.setattr(bus, "bus_mode", lambda: "redis")

    async def fake_get_redis():
        return redis

    monkeypatch.setattr(bus, "get_redis", fake_get_redis)

    with pytest.raises(bus.EventBusUnavailable, match="redis publish failed"):
        await bus.publish("task", "k", {"event_id": "e"})


@pytest.mark.asyncio
async def test_publish_keeps_event_bus_unavailable(monkeypatch):
    monkeypatch.setattr(bus, "bus_mode", lambda: "redis")

    async def broken_get_redis():
        raise bus.EventBusUnavailable("已经不可用")

    monkeypatch.setattr(bus, "get_redis", broken_get_redis)

    with pytest.raises(bus.EventBusUnavailable, match="已经不可用"):
        await bus.publish("task", "k", {"event_id": "e"})


# ─── bus：Stream 消息处理 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stream_message_rejects_bad_signature_to_dlq(monkeypatch):
    redis = _FakeRedis()
    handled = []
    monkeypatch.setattr(bus.settings, "event_signing_key", "sign-key")

    async def handler(envelope):
        handled.append(envelope)

    raw = json.dumps({"event_id": "unsigned"})
    await bus._process_stream_message(
        redis, "s", "g", "m1", {"payload": raw}, handler, "topic"
    )

    assert handled == []
    assert redis.acked == ["m1"]
    assert redis.dlq[0]["error"] == "invalid signature"


@pytest.mark.asyncio
async def test_stream_message_accepts_bytes_payload(monkeypatch):
    redis = _FakeRedis()
    handled = []
    _disable_signing(monkeypatch)

    async def handler(envelope):
        handled.append(envelope)

    await bus._process_stream_message(
        redis,
        "s",
        "g",
        "m2",
        {"payload": b'{"event_id": "bytes"}'},
        handler,
        "topic",
    )

    assert handled == [{"event_id": "bytes"}]
    assert redis.acked == ["m2"]


@pytest.mark.asyncio
async def test_stream_message_ack_failure_is_swallowed(monkeypatch):
    class _AckFailRedis(_FakeRedis):
        async def xack(self, stream, group, msg_id):
            raise RuntimeError("ack failed")

    redis = _AckFailRedis()
    _disable_signing(monkeypatch)
    observability.reset_swallowed_counts()

    async def handler(envelope):
        return None

    await bus._process_stream_message(
        redis, "s", "g", "m3", {"payload": "{}"}, handler, "topic"
    )

    assert observability.swallowed_counts()[
        "app.pro.bus:_process_stream_message"
    ] == 1


@pytest.mark.asyncio
async def test_stream_message_handler_error_writes_dlq_then_acks(monkeypatch):
    redis = _FakeRedis()
    _disable_signing(monkeypatch)

    async def handler(envelope):
        raise ValueError("业务失败")

    await bus._process_stream_message(
        redis, "s", "g", "m4", {"payload": "{}"}, handler, "topic"
    )

    assert redis.dlq[0]["error"] == "业务失败"
    assert redis.acked == ["m4"]


@pytest.mark.asyncio
async def test_stream_message_dlq_failure_still_acks(monkeypatch):
    redis = _FakeRedis()
    redis.fail_xadd = True
    _disable_signing(monkeypatch)
    observability.reset_swallowed_counts()

    async def handler(envelope):
        raise ValueError("业务失败")

    await bus._process_stream_message(
        redis, "s", "g", "m5", {"payload": "{}"}, handler, "topic"
    )

    assert redis.acked == ["m5"]
    assert observability.swallowed_counts()[
        "app.pro.bus:_process_stream_message"
    ] == 1


@pytest.mark.asyncio
async def test_stream_message_cancelled_does_not_ack(monkeypatch):
    redis = _FakeRedis()
    _disable_signing(monkeypatch)

    async def handler(envelope):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await bus._process_stream_message(
            redis, "s", "g", "m6", {"payload": "{}"}, handler, "topic"
        )
    assert redis.acked == []


# ─── bus：Redis Stream 消费循环 ──────────────────────────────────────

class _ConsumeRedis(_FakeRedis):
    def __init__(self, stop: asyncio.Event):
        super().__init__()
        self.stop = stop
        self.claimed = [
            ("100-0", [("m1", {"payload": "{}"}), ("m2", None)], []),
            ("0-0", [], []),
        ]
        self.reads = [
            [("iacp:bus:topic", [("m3", {"payload": "{}"})])],
        ]
        self.claim_start_ids: list[str] = []
        self.group_created = 0

    async def xgroup_create(self, *args, **kwargs):
        self.group_created += 1
        raise RuntimeError("BUSYGROUP 消费组已存在")

    async def xautoclaim(self, *args, **kwargs):
        self.claim_start_ids.append(kwargs.get("start_id"))
        return self.claimed.pop(0) if self.claimed else ("0-0", [], [])

    async def xreadgroup(self, **kwargs):
        if self.reads:
            return self.reads.pop(0)
        self.stop.set()
        return []


@pytest.mark.asyncio
async def test_redis_consume_claims_reads_and_advances_cursor(monkeypatch):
    stop = asyncio.Event()
    redis = _ConsumeRedis(stop)
    handled = []

    async def fake_get_redis():
        return redis

    async def handler(envelope):
        handled.append(envelope)

    monkeypatch.setattr(bus, "get_redis", fake_get_redis)
    monkeypatch.setattr(bus.settings, "pro_worker_poll_seconds", 0.001)
    monkeypatch.setattr(bus.settings, "pro_stream_claim_idle_ms", 1)
    _disable_signing(monkeypatch)

    try:
        await bus._redis_consume("topic", "g", "c", handler, stop)
    finally:
        from app.core import consumer_health

        consumer_health.reset("topic")

    # 消费组已存在时不中断；接管游标被推进后又复位
    assert redis.group_created == 1
    assert redis.claim_start_ids == ["0-0", "100-0"]
    assert len(handled) == 2
    assert redis.acked == ["m1", "m3"]


@pytest.mark.asyncio
async def test_redis_consume_retries_claim_and_read_failures(monkeypatch):
    stop = asyncio.Event()

    class _FlakyRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.claim_calls = 0
            self.read_calls = 0

        async def xgroup_create(self, *args, **kwargs):
            raise RuntimeError("BUSYGROUP")

        async def xautoclaim(self, *args, **kwargs):
            self.claim_calls += 1
            raise RuntimeError("Redis < 6.2 不支持 XAUTOCLAIM")

        async def xreadgroup(self, **kwargs):
            self.read_calls += 1
            if self.read_calls == 1:
                raise ConnectionError("读取超时")
            if self.read_calls == 2:
                return [("iacp:bus:topic", [("m9", {"payload": "{}"})])]
            stop.set()
            return []

    redis = _FlakyRedis()
    handled = []

    async def fake_get_redis():
        return redis

    async def handler(envelope):
        handled.append(envelope)

    monkeypatch.setattr(bus, "get_redis", fake_get_redis)
    monkeypatch.setattr(bus.settings, "pro_worker_poll_seconds", 0.001)
    _disable_signing(monkeypatch)

    try:
        await bus._redis_consume("topic2", "g", "c", handler, stop)
    finally:
        from app.core import consumer_health

        consumer_health.reset("topic2")

    # 接管连续失败 3 次后不再尝试，避免每个循环都打日志
    assert redis.claim_calls == 3
    assert redis.read_calls == 3
    assert handled == [{}]
    assert redis.acked == ["m9"]


# ─── bus：Kafka 消费循环 ─────────────────────────────────────────────

class _TopicPartition:
    def __init__(self, topic="task", partition=0):
        self.topic = topic
        self.partition = partition


class _KafkaMessage:
    def __init__(self, offset, value: bytes):
        self.offset = offset
        self.value = value


class _FakeKafkaConsumer:
    """getmany 按批次返回，用完后置位 stop，模拟消费循环自然退出。"""

    batches: list = []
    stop_event: asyncio.Event | None = None
    init_kwargs: dict = {}
    commit_log: list[dict] = []
    seek_log: list[tuple] = []
    instance: "_FakeKafkaConsumer | None" = None

    def __init__(self, *args, **kwargs):
        type(self).init_kwargs = kwargs
        type(self).commit_log = []
        type(self).seek_log = []
        type(self).instance = self
        self.args = args
        self.started = 0
        self.stopped = 0
        self._batches = list(type(self).batches)
        self._stop = type(self).stop_event

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def getmany(self, timeout_ms=0):
        if not self._batches:
            self._stop.set()
            return {}
        return self._batches.pop(0)

    async def commit(self, offsets):
        type(self).commit_log.append(offsets)

    async def seek(self, tp, offset):
        type(self).seek_log.append((tp, offset))


@pytest.mark.asyncio
async def test_kafka_consume_rejects_unsigned_and_commits_signed(monkeypatch):
    stop = asyncio.Event()
    tp = _TopicPartition()
    monkeypatch.setattr(bus.settings, "event_signing_key", "sign-key")
    unsigned = _KafkaMessage(1, json.dumps({"event_id": "bad"}).encode())
    signed_envelope = bus.sign_envelope({"event_id": "good"})
    signed = _KafkaMessage(2, json.dumps(signed_envelope).encode())

    _FakeKafkaConsumer.batches = [{tp: [unsigned]}, {tp: [signed]}, {}]
    _FakeKafkaConsumer.stop_event = stop
    _install_fake_aiokafka(monkeypatch, AIOKafkaConsumer=_FakeKafkaConsumer)
    monkeypatch.setattr(bus.settings, "kafka_bootstrap_servers", "localhost:9092")
    monkeypatch.setattr(bus.settings, "pro_worker_poll_seconds", 0.001)

    handled = []

    async def handler(envelope):
        handled.append(envelope)

    try:
        await bus._kafka_consume("task", "g", "c", handler, stop)
    finally:
        from app.core import consumer_health

        consumer_health.reset("task")

    assert [e["event_id"] for e in handled] == ["good"]
    assert handled[0]["signature"]
    # 未签名事件提交 offset 后被跳过，合法事件处理后也提交
    assert _FakeKafkaConsumer.commit_log == [{tp: 2}, {tp: 3}]
    assert _FakeKafkaConsumer.seek_log == []
    assert _FakeKafkaConsumer.instance.stopped == 1
    assert stop.is_set()


@pytest.mark.asyncio
async def test_kafka_consume_seeks_and_retries_transient_failure(monkeypatch):
    stop = asyncio.Event()
    tp = _TopicPartition()
    monkeypatch.setattr(bus.settings, "event_signing_key", "sign-key")
    envelope = bus.sign_envelope({"event_id": "e"})
    message = _KafkaMessage(7, json.dumps(envelope).encode())

    _FakeKafkaConsumer.batches = [{tp: [message]}, {tp: [message]}, {}]
    _FakeKafkaConsumer.stop_event = stop
    _install_fake_aiokafka(monkeypatch, AIOKafkaConsumer=_FakeKafkaConsumer)
    monkeypatch.setattr(bus.settings, "kafka_bootstrap_servers", "localhost:9092")
    monkeypatch.setattr(bus.settings, "pro_worker_poll_seconds", 0.001)

    attempts = 0

    async def handler(envelope):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("数据库瞬断")

    try:
        await bus._kafka_consume("task", "g", "c", handler, stop)
    finally:
        from app.core import consumer_health

        consumer_health.reset("task")

    # 首次失败退回 offset，第二次成功后提交
    assert attempts == 2
    assert _FakeKafkaConsumer.seek_log == [(tp, 7)]
    assert _FakeKafkaConsumer.commit_log == [{tp: 8}]
    assert stop.is_set()


@pytest.mark.asyncio
async def test_kafka_consume_gives_up_after_five_retries(monkeypatch):
    stop = asyncio.Event()
    tp = _TopicPartition()
    monkeypatch.setattr(bus.settings, "event_signing_key", "sign-key")
    envelope = bus.sign_envelope({"event_id": "e"})
    message = _KafkaMessage(1, json.dumps(envelope).encode())

    _FakeKafkaConsumer.batches = [{tp: [message]} for _ in range(6)]
    _FakeKafkaConsumer.stop_event = stop
    _install_fake_aiokafka(monkeypatch, AIOKafkaConsumer=_FakeKafkaConsumer)
    monkeypatch.setattr(bus.settings, "kafka_bootstrap_servers", "localhost:9092")
    monkeypatch.setattr(bus.settings, "pro_worker_poll_seconds", 0.001)

    attempts = 0

    async def handler(envelope):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("持续失败")

    try:
        await bus._kafka_consume("task", "g", "c", handler, stop)
    finally:
        from app.core import consumer_health

        consumer_health.reset("task")

    # 5 次重试后放弃并提交，避免毒消息堵塞分区
    assert attempts == 6
    assert len(_FakeKafkaConsumer.seek_log) == 5
    assert _FakeKafkaConsumer.commit_log == [{tp: 2}]
    assert _FakeKafkaConsumer.init_kwargs["enable_auto_commit"] is False
    assert stop.is_set()


# ─── bus：broker 预检的防御分支 ─────────────────────────────────────

@pytest.mark.asyncio
async def test_brokers_preflight_skips_non_callable_and_missing_host():
    class _Meta:
        pass

    class _Consumer:
        def __init__(self, brokers):
            self._client = SimpleNamespace(cluster=SimpleNamespace(brokers=brokers))

    # brokers 不是可调用对象：直接放行
    await bus._assert_brokers_resolvable(_Consumer(123), "topic")

    # 元数据没有 host 字段：跳过解析，不抛错
    await bus._assert_brokers_resolvable(_Consumer(lambda: [_Meta()]), "topic")

    # 返回值既不是 dict 也不是序列：放行
    await bus._assert_brokers_resolvable(_Consumer(lambda: "unknown"), "topic")
