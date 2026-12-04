"""
多模型 LLM 客户端 — 支持 OpenAI 兼容 API 和 Anthropic Messages API。

模型配置优先来自 Agent 注册时写入数据库的 api_key / model / api_format；
数据库无可用配置时回退到后端环境变量，保证干净环境可以完成意图解析。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from enum import Enum
from typing import AsyncIterator

from loguru import logger
from openai import AsyncOpenAI


class ApiFormat(str, Enum):
    OPENAI_CHAT = "openai_chat"
    ANTHROPIC_MESSAGES = "anthropic_messages"


@dataclass
class ModelConfig:
    """单个模型的配置。"""
    provider: str
    api_key: str
    base_url: str
    model: str
    api_format: ApiFormat = ApiFormat.OPENAI_CHAT


_openai_clients: dict[str, AsyncOpenAI] = {}
_MAX_CACHED_CLIENTS = 32


def _get_or_create_openai_client(config: ModelConfig) -> AsyncOpenAI:
    if not (config.base_url or "").strip():
        raise ValueError("OpenAI 兼容接口必须显式配置 base_url，禁止使用库默认端点")
    # 用完整密钥的哈希做指纹，避免不同密钥前 8 位相同导致复用旧客户端
    digest = hashlib.sha256(config.api_key.encode("utf-8")).hexdigest()[:16]
    key = f"{config.base_url}|{digest}"
    if key not in _openai_clients:
        if len(_openai_clients) >= _MAX_CACHED_CLIENTS:
            _openai_clients.pop(next(iter(_openai_clients)))
        kwargs = {
            "api_key": config.api_key,
            "timeout": float(os.environ.get("LLM_TIMEOUT_SECONDS", "120")),
            "max_retries": 2,
        }
        if config.base_url:
            kwargs["base_url"] = config.base_url
        _openai_clients[key] = AsyncOpenAI(**kwargs)
    return _openai_clients[key]


# ─── 从 Agent ORM 对象解析模型配置 ───────────────────────────────────

def _infer_base_url(model: str, api_format: ApiFormat, provider: str = "") -> str:
    """根据提供商和模型名推断 base_url；无法安全推断时要求显式配置。"""
    provider_key = (provider or "").strip().lower()
    provider_endpoints = {
        "openai": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com",
        "deepseek": "https://api.deepseek.com/v1",
        "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "glm": "https://open.bigmodel.cn/api/paas/v4",
        "zhipu": "https://open.bigmodel.cn/api/paas/v4",
        "moonshot": "https://api.moonshot.cn/v1",
        "siliconflow": "https://api.siliconflow.cn/v1",
    }
    if provider_key in provider_endpoints:
        return provider_endpoints[provider_key]

    if api_format == ApiFormat.ANTHROPIC_MESSAGES or model.lower().startswith("claude"):
        return "https://api.anthropic.com"

    model_lower = model.lower()
    if "gpt" in model_lower or model_lower.startswith(("o1", "o3")):
        return "https://api.openai.com/v1"

    # 常见 OpenAI 兼容提供商，避免用户漏填 base_url 时错误地请求 api.openai.com
    known_endpoints = {
        "deepseek": "https://api.deepseek.com/v1",
        "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "glm": "https://open.bigmodel.cn/api/paas/v4",
        "moonshot": "https://api.moonshot.cn/v1",
        "siliconflow": "https://api.siliconflow.cn/v1",
    }
    for keyword, endpoint in known_endpoints.items():
        if keyword in model_lower:
            return endpoint

    raise ValueError(
        f"无法推断模型 {model!r} 的 API 地址，请显式配置 base_url，避免将密钥发送到默认 OpenAI 端点"
    )


def resolve_model_config(agent) -> ModelConfig | None:
    """从 Agent ORM 对象解析出 ModelConfig。

    解密存储的 api_key，优先使用 Agent 显式指定的 base_url，
    否则根据 model 名推断。
    """
    from app.schemas.agent import decrypt_api_key

    if not agent.api_key_hash or not agent.model:
        return None

    try:
        plain_key = decrypt_api_key(agent.api_key_hash)
    except Exception as e:
        logger.warning(f"[LLM] Agent {agent.id[:8]} 密钥解密失败: {e}")
        return None

    fmt_value = getattr(agent, "api_format", "") or "openai_chat"
    try:
        api_format = ApiFormat(fmt_value)
    except ValueError:
        api_format = ApiFormat.OPENAI_CHAT

    # 优先使用 Agent 注册时填写的 base_url
    provider = getattr(agent, "type", "") or "custom"
    base_url = getattr(agent, "base_url", "") or ""
    if not base_url:
        base_url = _infer_base_url(agent.model, api_format, provider)

    return ModelConfig(
        provider=provider,
        api_key=plain_key,
        base_url=base_url,
        model=agent.model,
        api_format=api_format,
    )


def resolve_env_model_config() -> ModelConfig | None:
    """从后端环境变量解析意图解析模型配置。"""
    from app.config import settings

    model = (settings.llm_model or "").strip()
    api_key = (settings.llm_api_key or "").strip()
    if not model or not api_key:
        return None

    try:
        api_format = ApiFormat((settings.llm_api_format or "openai_chat").strip())
    except ValueError:
        api_format = ApiFormat.OPENAI_CHAT

    provider = (settings.llm_provider or "custom").strip() or "custom"
    base_url = (settings.llm_base_url or "").strip() or _infer_base_url(
        model, api_format, provider
    )
    return ModelConfig(
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        api_format=api_format,
    )


async def resolve_first_agent_config(db) -> ModelConfig:
    """解析意图解析用的模型配置。

    优先级：
      1. 后端环境变量 LLM_MODEL + LLM_API_KEY（显式声明的"意图解析专用模型"，
         不依赖注册顺序——想用最强模型做解析，直接在 .env 配置即可）
      2. 数据库里第一个有模型配置的可用 Agent（在线/忙碌优先，再按注册时间）
    """
    from sqlalchemy import case, select

    from app.models.agent import Agent

    env_config = resolve_env_model_config()
    if env_config:
        logger.info(f"[LLM] 意图解析使用环境变量专用模型: {env_config.model}")
        return env_config

    # 在线/忙碌的 Agent 优先，避免意图解析选中已离线实例；都不可用时再退回全表
    online_first = case((Agent.status.in_(("online", "busy")), 0), else_=1)
    result = await db.execute(
        select(Agent)
        .where(Agent.model != "")
        .order_by(online_first, Agent.created_at)
    )
    for agent in result.scalars().all():
        cfg = resolve_model_config(agent)
        if cfg:
            logger.info(f"[LLM] 意图解析使用 Agent {agent.name}({agent.id[:8]}) 的模型: {cfg.model}")
            return cfg

    raise RuntimeError(
        "未找到可用模型配置。请注册并配置 Agent 的 model/api_key，"
        "或设置后端 LLM_PROVIDER、LLM_API_KEY、LLM_MODEL 环境变量。"
    )


# ─── API 调用 ───────────────────────────────────────────────────────

async def chat_completion_with_config(
    config: ModelConfig,
    messages: list[dict],
    temperature: float = 0.3,
    profile: str = "flash",
) -> str:
    """使用指定 ModelConfig 调用 LLM。

    ``profile="pro"`` 时优先走 LangChain 适配层（方案 7.2）；
    依赖缺失或调用失败时由适配层回落到本模块的原版封装。
    Flash 调用保持原版路径，行为不变。
    """
    if profile == "pro":
        from app.pro.llm_adapter import pro_chat_completion

        call = await pro_chat_completion(config, messages, temperature)
        return call.text
    if config.api_format == ApiFormat.OPENAI_CHAT:
        return await _chat_openai(config, messages, temperature)
    elif config.api_format == ApiFormat.ANTHROPIC_MESSAGES:
        return await _chat_anthropic(config, messages, temperature)
    else:
        raise ValueError(f"不支持的 API 格式: {config.api_format}")


async def _chat_openai(
    config: ModelConfig,
    messages: list[dict],
    temperature: float,
) -> str:
    client = _get_or_create_openai_client(config)
    # 单次输出的 token 上限可用 LLM_MAX_TOKENS 调整（生成大文件时默认 8192 可能截断）
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))
    response = await client.chat.completions.create(
        model=config.model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if not response.choices:
        raise RuntimeError(f"LLM 未返回任何候选结果（model={config.model}）")
    content = response.choices[0].message.content
    if not content or not content.strip():
        finish_reason = response.choices[0].finish_reason
        raise RuntimeError(
            f"LLM 返回空内容（model={config.model}, finish_reason={finish_reason}）"
        )
    return content


async def _chat_anthropic(
    config: ModelConfig,
    messages: list[dict],
    temperature: float,
) -> str:
    import httpx

    if not (config.base_url or "").strip():
        raise ValueError("Anthropic 格式需要配置 base_url（如 https://api.anthropic.com）")

    system_prompt = ""
    anthropic_messages: list[dict] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_prompt = content
        elif role in ("user", "assistant"):
            anthropic_messages.append({"role": role, "content": content})

    headers = {
        "x-api-key": config.api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    # 多数 Anthropic 兼容模型的上限在 8k~32k，64k 会直接 400；
    # ANTHROPIC_MAX_TOKENS 优先（历史变量），未设置时回落到统一的 LLM_MAX_TOKENS
    max_tokens = int(
        os.environ.get("ANTHROPIC_MAX_TOKENS")
        or os.environ.get("LLM_MAX_TOKENS")
        or "8192"
    )
    body: dict = {
        "model": config.model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": anthropic_messages,
    }
    if system_prompt:
        body["system"] = system_prompt

    base = config.base_url.rstrip("/")
    # 兼容中转站已经把 /v1 写进 base_url 的情况，避免 /v1/v1/messages
    endpoint = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"

    timeout = float(os.environ.get("LLM_TIMEOUT_SECONDS", "120"))
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        content = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        if not content.strip():
            # 与 OpenAI 分支保持一致：空响应视为失败，交给上层自愈/重试处理，
            # 而不是返回空串后被校验器判失败却又不触发重试。
            raise RuntimeError(
                f"LLM 返回空内容（model={config.model}, "
                f"stop_reason={data.get('stop_reason')}）"
            )
        return content


# ─── 流式输出 ───────────────────────────────────────────────────────

async def chat_completion_stream_with_config(
    config: ModelConfig,
    messages: list[dict],
    temperature: float = 0.3,
) -> AsyncIterator[str]:
    """流式调用 LLM，逐段产出文本增量。

    只产出正文文本 delta；工具调用不在此通道处理（用 chat_completion_with_tools）。
    任何一处出错都以异常结束迭代器，调用方无需自己拼接完整文本。
    """
    if config.api_format == ApiFormat.OPENAI_CHAT:
        async for delta in _stream_openai(config, messages, temperature):
            yield delta
    elif config.api_format == ApiFormat.ANTHROPIC_MESSAGES:
        async for delta in _stream_anthropic(config, messages, temperature):
            yield delta
    else:
        raise ValueError(f"不支持的 API 格式: {config.api_format}")


async def _stream_openai(
    config: ModelConfig,
    messages: list[dict],
    temperature: float,
) -> AsyncIterator[str]:
    client = _get_or_create_openai_client(config)
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))
    produced = False
    stream = await client.chat.completions.create(
        model=config.model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        stream=True,
    )
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        text = getattr(delta, "content", None)
        if text:
            produced = True
            yield text
    if not produced:
        raise RuntimeError(f"LLM 流式响应为空（model={config.model}）")


async def _stream_anthropic(
    config: ModelConfig,
    messages: list[dict],
    temperature: float,
) -> AsyncIterator[str]:
    import httpx

    if not (config.base_url or "").strip():
        raise ValueError("Anthropic 格式需要配置 base_url（如 https://api.anthropic.com）")

    system_prompt, anthropic_messages = _split_anthropic_messages(messages)
    headers = _anthropic_headers(config)
    max_tokens = int(
        os.environ.get("ANTHROPIC_MAX_TOKENS")
        or os.environ.get("LLM_MAX_TOKENS")
        or "8192"
    )
    body: dict = {
        "model": config.model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": anthropic_messages,
        "stream": True,
    }
    if system_prompt:
        body["system"] = system_prompt

    base = config.base_url.rstrip("/")
    endpoint = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    timeout = float(os.environ.get("LLM_TIMEOUT_SECONDS", "120"))
    produced = False
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", endpoint, headers=headers, json=body) as resp:
            resp.raise_for_status()
            async for event in _anthropic_sse_events(resp):
                if event.get("type") == "content_block_delta":
                    text = (event.get("delta") or {}).get("text", "")
                    if text:
                        produced = True
                        yield text
                elif event.get("type") == "error":
                    raise RuntimeError(
                        f"Anthropic 流式错误: {event.get('error')}"
                    )
    if not produced:
        raise RuntimeError(f"LLM 流式响应为空（model={config.model}）")


def _split_anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """把 OpenAI 风格 messages 拆成 (system_prompt, anthropic_messages)。"""
    system_prompt = ""
    anthropic_messages: list[dict] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_prompt = content
        elif role in ("user", "assistant"):
            anthropic_messages.append({"role": role, "content": content})
    return system_prompt, anthropic_messages


def _anthropic_headers(config: ModelConfig) -> dict:
    return {
        "x-api-key": config.api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }


async def _anthropic_sse_events(resp) -> AsyncIterator[dict]:
    """解析 Anthropic SSE 流，产出 JSON 事件。"""
    import json

    data_lines: list[str] = []
    async for line in resp.aiter_lines():
        line = line.strip()
        if not line:
            # 空行 = 事件边界，flush 已累积的 data
            if data_lines:
                try:
                    yield json.loads("\n".join(data_lines))
                except json.JSONDecodeError:
                    pass
                data_lines = []
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
        # event:/id:/retry: 等注释行忽略
    if data_lines:
        try:
            yield json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            pass


# ─── 工具调用 ───────────────────────────────────────────────────────

@dataclass
class LLMToolCall:
    """归一化的工具调用请求（两种 API 格式统一到此结构）。"""
    id: str
    name: str
    arguments: dict  # 已解析的 JSON 参数；解析失败时保留原始字符串在 raw_arguments
    raw_arguments: str = ""


@dataclass
class LLMToolResult:
    """工具调用轮次的完整返回。"""
    content: str = ""
    tool_calls: list[LLMToolCall] = None  # type: ignore[assignment]
    finish_reason: str = ""  # "stop" | "tool_calls" | ...

    def __post_init__(self):
        if self.tool_calls is None:
            self.tool_calls = []


def _normalize_openai_tool_calls(message) -> list[LLMToolCall]:
    calls = []
    for tc in getattr(message, "tool_calls", None) or []:
        args_raw = tc.function.arguments or ""
        try:
            import json as _json
            args = _json.loads(args_raw) if args_raw.strip() else {}
            if not isinstance(args, dict):
                args = {}
        except Exception:
            args = {}
        calls.append(LLMToolCall(
            id=tc.id or "",
            name=tc.function.name or "",
            arguments=args,
            raw_arguments=args_raw,
        ))
    return calls


def _normalize_anthropic_tool_use(blocks: list[dict]) -> list[LLMToolCall]:
    calls = []
    for block in blocks or []:
        if block.get("type") != "tool_use":
            continue
        calls.append(LLMToolCall(
            id=block.get("id", ""),
            name=block.get("name", ""),
            arguments=block.get("input") or {},
            raw_arguments="",
        ))
    return calls


async def chat_completion_with_tools(
    config: ModelConfig,
    messages: list[dict],
    tools: list[dict],
    temperature: float = 0.3,
) -> LLMToolResult:
    """带工具定义调用 LLM，返回文本 + 归一化的工具调用请求。

    tools 格式：OpenAI 风格 [{"type": "function", "function": {name, description,
    parameters}}]。Anthropic 分支会自动转换为 {name, description, input_schema}。
    调用方拿到 tool_calls 后自行执行工具，把结果以 role=tool（OpenAI）/ 含
    tool_result 的 user 消息（Anthropic）追加后再次调用本函数循环。
    """
    if config.api_format == ApiFormat.OPENAI_CHAT:
        return await _chat_openai_with_tools(config, messages, tools, temperature)
    elif config.api_format == ApiFormat.ANTHROPIC_MESSAGES:
        return await _chat_anthropic_with_tools(config, messages, tools, temperature)
    else:
        raise ValueError(f"不支持的 API 格式: {config.api_format}")


async def _chat_openai_with_tools(
    config: ModelConfig,
    messages: list[dict],
    tools: list[dict],
    temperature: float,
) -> LLMToolResult:
    client = _get_or_create_openai_client(config)
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))
    response = await client.chat.completions.create(
        model=config.model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        tools=tools,
    )
    if not response.choices:
        raise RuntimeError(f"LLM 未返回任何候选结果（model={config.model}）")
    message = response.choices[0].message
    return LLMToolResult(
        content=message.content or "",
        tool_calls=_normalize_openai_tool_calls(message),
        finish_reason=response.choices[0].finish_reason or "",
    )


async def _chat_anthropic_with_tools(
    config: ModelConfig,
    messages: list[dict],
    tools: list[dict],
    temperature: float,
) -> LLMToolResult:
    import httpx

    if not (config.base_url or "").strip():
        raise ValueError("Anthropic 格式需要配置 base_url（如 https://api.anthropic.com）")

    system_prompt, anthropic_messages = _split_anthropic_messages(messages)
    # OpenAI tools 格式 → Anthropic 格式
    anthropic_tools = [
        {
            "name": t["function"]["name"],
            "description": t["function"].get("description", ""),
            "input_schema": t["function"].get("parameters") or {"type": "object"},
        }
        for t in tools
    ]

    headers = _anthropic_headers(config)
    max_tokens = int(
        os.environ.get("ANTHROPIC_MAX_TOKENS")
        or os.environ.get("LLM_MAX_TOKENS")
        or "8192"
    )
    body: dict = {
        "model": config.model,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": anthropic_messages,
        "tools": anthropic_tools,
    }
    if system_prompt:
        body["system"] = system_prompt

    base = config.base_url.rstrip("/")
    endpoint = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    timeout = float(os.environ.get("LLM_TIMEOUT_SECONDS", "120"))
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(endpoint, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
        content = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        return LLMToolResult(
            content=content,
            tool_calls=_normalize_anthropic_tool_use(data.get("content", [])),
            finish_reason=data.get("stop_reason") or "",
        )
