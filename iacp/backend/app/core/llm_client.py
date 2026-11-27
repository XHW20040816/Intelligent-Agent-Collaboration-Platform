"""
多模型 LLM 客户端 — 支持 OpenAI 兼容 API 和 Anthropic Messages API。

模型配置完全来自 Agent 注册时写入数据库的 api_key / model / api_format。
后端不做任何硬编码默认模型——无已注册 Agent 时将报错。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from openai import AsyncOpenAI
from loguru import logger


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

def _infer_base_url(model: str, api_format: ApiFormat) -> str:
    """根据模型名推断默认 base_url。无法推断时返回空字符串（OpenAI 库将使用 api.openai.com 默认值）。"""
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

    return ""  # 未知模型 → 使用 OpenAI 默认端点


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
    base_url = getattr(agent, "base_url", "") or ""
    if not base_url:
        base_url = _infer_base_url(agent.model, api_format)

    return ModelConfig(
        provider=getattr(agent, "type", "") or "custom",
        api_key=plain_key,
        base_url=base_url,
        model=agent.model,
        api_format=api_format,
    )


async def resolve_first_agent_config(db) -> ModelConfig:
    """从数据库中查找第一个有有效模型配置的 Agent。

    用于意图解析等无 Agent 上下文的场景。

    Raises:
        RuntimeError: 未找到任何已注册且配置了模型的 Agent
    """
    from sqlalchemy import case, select
    from app.models.agent import Agent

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
        "未找到任何已注册且配置了模型 API Key 的 Agent。"
        "请先通过 POST /api/v1/agents 注册一个 Agent，并在注册时填写 model 和 api_key。"
    )


# ─── API 调用 ───────────────────────────────────────────────────────

async def chat_completion_with_config(
    config: ModelConfig,
    messages: list[dict],
    temperature: float = 0.3,
) -> str:
    """使用指定 ModelConfig 调用 LLM。"""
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
    response = await client.chat.completions.create(
        model=config.model,
        messages=messages,
        temperature=temperature,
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

    # 多数 Anthropic 兼容模型的上限在 8k~32k，64k 会直接 400；可用环境变量覆盖
    max_tokens = int(os.environ.get("ANTHROPIC_MAX_TOKENS", "8192"))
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
        for block in data.get("content", []):
            if block.get("type") == "text":
                return block["text"]
        return ""
