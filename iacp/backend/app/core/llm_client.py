"""
多模型 LLM 客户端 — 支持 OpenAI 兼容 API 和 Anthropic Messages API。

模型配置优先来自 Agent 注册时写入数据库的 api_key / model / api_format；
数据库无可用配置时回退到后端环境变量，保证干净环境可以完成意图解析。
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import AsyncIterator

from loguru import logger
from openai import AsyncOpenAI

from app.core.observability import log_swallowed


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
    # 配置来源 Agent（用于故障时标记具体实例）；环境变量配置为空
    agent_id: str = ""
    # 首选配置失败时的备用候选（来自其他已注册 Agent）
    fallbacks: list["ModelConfig"] = field(default_factory=list)


_openai_clients: dict[str, AsyncOpenAI] = {}
_MAX_CACHED_CLIENTS = 32
# 进程内记录模型调用已明确失败的 Agent（401/404/模型不存在），后续排序靠后
_bad_agent_ids: set[str] = set()


_BLOCKED_BASE_URL_HOSTS = {"metadata", "metadata.google.internal", "instance-data"}


def _assert_safe_base_url(base_url: str) -> None:
    """校验 base_url：只允许 http(s)，拒绝云元数据地址。

    私网与回环地址保持放行（本机 Ollama、内网模型网关都是合法用法），但
    169.254.0.0/16（AWS/GCP/阿里云元数据）与 metadata 主机名必须拒绝：
    能访问它就等于能拿实例角色凭据，属于典型 SSRF 提权面。
    """
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"base_url 必须是 http/https：{base_url}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"base_url 缺少主机名：{base_url}")
    if host in _BLOCKED_BASE_URL_HOSTS:
        raise ValueError(f"base_url 指向云元数据服务，已拒绝：{base_url}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        raise ValueError(f"base_url 指向元数据/不可用地址，已拒绝：{base_url}")


def _get_or_create_openai_client(config: ModelConfig) -> AsyncOpenAI:
    if not (config.base_url or "").strip():
        raise ValueError("OpenAI 兼容接口必须显式配置 base_url，禁止使用库默认端点")
    _assert_safe_base_url(config.base_url)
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
        agent_id=str(getattr(agent, "id", "") or ""),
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


async def _registered_agent_configs(
    db, owner_id: str | None = None
) -> list[ModelConfig]:
    """按优先级返回可用 Agent 的模型配置（不读环境变量）。

    在线/忙碌的 Agent 优先，近期模型调用报错的 Agent 排到最后，避免首选
    配置失效时每次都先撞一次 401/404。

    owner_id 为空时只取全局智能体（owner_id IS NULL，管理员或 Agent 进程
    注册）；非空时取"本人私有 + 全局"，本人优先。全局配置是平台默认值，
    不属于任何普通用户，因此不会读到别人的私有密钥。
    """
    from sqlalchemy import case, or_, select

    from app.models.agent import Agent

    online_first = case((Agent.status.in_(("online", "busy")), 0), else_=1)
    healthy_first = case(
        (or_(Agent.last_error.is_(None), Agent.last_error == ""), 0), else_=1
    )
    # 本人私有智能体优先；全局智能体（owner_id IS NULL，由管理员或 Agent
    # 进程注册）作为平台默认兜底。全局配置不属于任何普通用户，用它不算
    # "借用他人密钥"；若只认本人，管理员把 5 个全局智能体配好后自己提交
    # 任务反而找不到任何可用模型。
    mine_first = case((Agent.owner_id == owner_id, 0), else_=1) if owner_id else None
    owner_filter = (
        or_(Agent.owner_id == owner_id, Agent.owner_id.is_(None))
        if owner_id
        else Agent.owner_id.is_(None)
    )
    stmt = (
        select(Agent)
        # 只取"在服"的 Agent：paused（被管理员停用）与 pending（待审核）即使
        # 还留着 model/api_key/base_url，也不能进入兜底链——否则主配置 401/404
        # 时会把用户源码和提示词发到一个已被停用/未审核的地址。
        # error 保留但排在最后（healthy_first）：它是任务失败标记，不代表
        # 模型凭据失效，直接剔除会让"任务失败后彻底没有可用模型"。
        .where(
            Agent.model != "",
            Agent.status.notin_(("paused", "pending")),
            owner_filter,
        )
    )
    order = [mine_first] if mine_first is not None else []
    result = await db.execute(stmt.order_by(*order, online_first, healthy_first, Agent.created_at))
    configs: list[tuple] = []
    for agent in result.scalars().all():
        cfg = resolve_model_config(agent)
        if cfg:
            configs.append((agent, cfg))
    # 进程内已知失效的 Agent 排到最后，避免每次都先撞一次 401/404
    healthy = [cfg for agent, cfg in configs if str(agent.id) not in _bad_agent_ids]
    unhealthy = [cfg for agent, cfg in configs if str(agent.id) in _bad_agent_ids]
    return healthy + unhealthy


async def _first_registered_agent_config(db, owner_id: str | None = None) -> ModelConfig | None:
    """从数据库里第一个有模型配置的可用 Agent 解析配置（不读环境变量）。"""
    configs = await _registered_agent_configs(db, owner_id)
    return configs[0] if configs else None


async def resolve_registered_agent_config(
    db, owner_id: str | None = None
) -> ModelConfig | None:
    """只从「前端 Agents 页注册」的数据库配置解析模型（不读 .env）。

    Pro 的 AutoGen/CrewAI 真实后端用这个入口：凭据必须来自用户注册，
    backend/.env 不再需要任何 LLM 密钥。返回的首选配置会附带其余候选，
    调用失败时可自动切换。

    owner_id 传任务所属用户：严格只用该用户自己的智能体，取不到就返回
    None 由调用方回退（内置流程 / Agent 本地配置），绝不借用他人的密钥。
    """
    configs = await _registered_agent_configs(db, owner_id)
    if not configs:
        return None
    primary, fallbacks = configs[0], configs[1:]
    primary.fallbacks = fallbacks
    logger.info(
        f"[LLM] Pro 扩展使用前端注册的模型: {primary.model}"
        + (f"（备用候选 {len(fallbacks)} 个）" if fallbacks else "")
    )
    return primary


async def resolve_agent_config_by_id(
    db, agent_id: str, owner_id: str | None = None
) -> ModelConfig | None:
    """按 Agent id 解析"它自己"注册的模型配置；取不到时返回 None 由调用方回退。

    令牌里带 agent_id 却仍用"第一个注册的模型"，等于给低成本 Agent 开了
    借用最贵模型的通道（成本与模型策略越权）。这里按 id 精确取，并把其余
    Agent 作为故障转移候选。

    owner_id 非空时会校验该 Agent 的归属：子任务里出现别人的 agent_id 时
    直接返回 None，避免用他人密钥执行本次任务。
    """
    if not agent_id:
        return None

    from app.models.agent import Agent

    agent = await db.get(Agent, agent_id)
    if agent is None or not (agent.model or "").strip():
        return None
    if owner_id and agent.owner_id != owner_id:
        return None
    config = resolve_model_config(agent)
    if config is None:
        return None
    config.fallbacks = [
        c
        for c in await _registered_agent_configs(db, owner_id)
        if c.agent_id != str(agent.id)
    ]
    return config


async def resolve_first_agent_config(
    db, owner_id: str | None = None
) -> ModelConfig:
    """解析"默认模型"配置（意图解析、无绑定 Agent 的执行、通用节点共用）。

    优先级：
      1. 数据库里第一个有模型配置的可用 Agent——前端 Agents 页注册的
         model/api_key/base_url，加密入库。产品口径是"前端改模型，全链路立刻
         跟着变"，所以表优先：不重启进程、也不受 .env 影响。
      2. 表里没有可用 Agent（全新环境 / 全部 paused / 离线演示）时才回退到
         后端环境变量 LLM_MODEL + LLM_API_KEY。环境变量只有一个来源、无法运行时
         切换，只作部署级兜底。
    首选失败时自动尝试其余候选 Agent（挂到 ``fallbacks``）。
    """
    configs = await _registered_agent_configs(db, owner_id)
    if configs:
        primary, fallbacks = configs[0], configs[1:]
        primary.fallbacks = fallbacks
        logger.info(
            f"[LLM] 意图解析使用 Agent 注册的模型: {primary.model}"
            + (f"（备用候选 {len(fallbacks)} 个）" if fallbacks else "")
        )
        return primary

    env_config = resolve_env_model_config()
    if env_config:
        logger.warning(
            f"[LLM] 表内无可用 Agent 模型，意图解析回退到环境变量: {env_config.model}"
        )
        return env_config

    raise RuntimeError(
        "未找到可用模型配置。请注册并配置 Agent 的 model/api_key，"
        "或设置后端 LLM_PROVIDER、LLM_API_KEY、LLM_MODEL 环境变量。"
    )


# ─── API 调用 ───────────────────────────────────────────────────────

_CONFIG_ERROR_HINTS = (
    "401",
    "403",
    "404",
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "permission",
    "not found",
    "does not exist",
    "model_not_found",
    "model not found",
    "no such model",
)


def _looks_like_config_error(error: Exception) -> bool:
    text = f"{type(error).__name__}: {error}".lower()
    return any(hint in text for hint in _CONFIG_ERROR_HINTS)


async def _mark_agent_model_error(config: ModelConfig, error: Exception) -> None:
    """把模型调用失败写回 Agent（best-effort，独立 session 不干扰调用方事务）。"""
    if not config.agent_id:
        return
    if _looks_like_config_error(error):
        _bad_agent_ids.add(config.agent_id)
    try:
        from sqlalchemy import update

        from app.db import async_session
        from app.models.agent import Agent

        async with async_session() as db:
            await db.execute(
                update(Agent)
                .where(Agent.id == config.agent_id)
                .values(last_error=f"模型调用失败: {str(error)[:200]}")
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - 标记失败不影响主调用链
        logger.debug(f"[LLM] 标记 Agent {config.agent_id[:8]} 模型错误失败: {exc}")


def _record_usage_sink(sink: list | None, prompt_tokens: object, completion_tokens: object) -> None:
    """把厂商回传的 token 用量塞进调用方给的 sink（None 表示这次不需要计量）。

    用 sink 而不是返回值：``chat_completion_with_config`` 的契约是"返回文本"，
    上百处调用方依赖它；计量属于旁路关注点，不能为了计量改所有签名。
    """
    if sink is None:
        return
    sink.append(
        {
            "prompt_tokens": max(0, int(prompt_tokens or 0)),
            "completion_tokens": max(0, int(completion_tokens or 0)),
        }
    )


async def _call_once(
    config: ModelConfig,
    messages: list[dict],
    temperature: float,
    profile: str,
    usage_sink: list | None = None,
) -> str:
    if profile == "pro":
        from app.pro.llm_adapter import pro_chat_completion

        call = await pro_chat_completion(config, messages, temperature)
        return call.text
    if config.api_format == ApiFormat.OPENAI_CHAT:
        return await _chat_openai(config, messages, temperature, usage_sink)
    if config.api_format == ApiFormat.ANTHROPIC_MESSAGES:
        return await _chat_anthropic(config, messages, temperature, usage_sink)
    raise ValueError(f"不支持的 API 格式: {config.api_format}")


async def chat_completion_with_config(
    config: ModelConfig,
    messages: list[dict],
    temperature: float = 0.3,
    profile: str = "flash",
    usage_sink: list | None = None,
) -> str:
    """使用指定 ModelConfig 调用 LLM；首选失败时依次尝试 fallbacks。

    ``profile="pro"`` 时优先走 LangChain 适配层（方案 7.2）；
    依赖缺失或调用失败时由适配层回落到本模块的原版封装。
    Flash 调用保持原版路径，行为不变。

    401/404/模型不存在等配置类错误会把对应 Agent 标记为 last_error，
    并在进程内排到候选末尾，避免每次请求都先撞同一个坏配置。
    """
    candidates = [config, *getattr(config, "fallbacks", [])]
    last_error: Exception | None = None
    failures: list[str] = []
    for index, candidate in enumerate(candidates):
        try:
            result = await _call_once(candidate, messages, temperature, profile, usage_sink)
        except Exception as exc:  # noqa: BLE001 - 需要尝试后续候选
            last_error = exc
            # 记录每个候选的失败原因：全部失败时把摘要抛给调用方，前端才能
            # 显示"是模型名不对还是密钥失效"，而不是笼统的"解析失败"。
            failures.append(f"{candidate.model}: {_short_error(exc)}")
            logger.warning(
                f"[LLM] 模型调用失败（{candidate.provider}/{candidate.model}）: {exc}"
            )
            await _mark_agent_model_error(candidate, exc)
            if index + 1 < len(candidates):
                logger.warning("[LLM] 切换到下一个候选 Agent")
                continue
            if failures:
                raise RuntimeError(
                    f"{len(failures)} 个模型全部调用失败 → " + "；".join(failures[:4])
                ) from last_error
            raise  # pragma: no cover - 防御：有异常必然有 failure 记录
        # 调用成功后解除失效标记：用户修好密钥/模型后不必重启进程才恢复优先级
        if candidate.agent_id:
            _bad_agent_ids.discard(candidate.agent_id)
        return result
    raise last_error or RuntimeError("没有可用的模型配置")  # pragma: no cover - 候选至少一个


def _short_error(error: Exception) -> str:
    """把供应商返回压成一行，用于错误提示（保留状态码与首句原因）。"""
    text = " ".join(str(error).split())
    return text[:160]


async def _chat_openai(
    config: ModelConfig,
    messages: list[dict],
    temperature: float | None,
    usage_sink: list | None = None,
) -> str:
    client = _get_or_create_openai_client(config)
    # 单次输出的 token 上限可用 LLM_MAX_TOKENS 调整（生成大文件时默认 8192 可能截断）
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))
    kwargs: dict = {
        "model": config.model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    # None = 不提交采样温度：部分推理模型对 temperature 直接报 400
    if temperature is not None:
        kwargs["temperature"] = temperature
    response = await client.chat.completions.create(**kwargs)
    if not response.choices:
        raise RuntimeError(f"LLM 未返回任何候选结果（model={config.model}）")
    content = response.choices[0].message.content
    if not content or not content.strip():
        finish_reason = response.choices[0].finish_reason
        raise RuntimeError(
            f"LLM 返回空内容（model={config.model}, finish_reason={finish_reason}）"
        )
    usage = getattr(response, "usage", None)
    if usage is not None:
        _record_usage_sink(
            usage_sink,
            getattr(usage, "prompt_tokens", 0),
            getattr(usage, "completion_tokens", 0),
        )
    return content


async def _chat_anthropic(
    config: ModelConfig,
    messages: list[dict],
    temperature: float | None,
    usage_sink: list | None = None,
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
        "messages": anthropic_messages,
    }
    if temperature is not None:
        body["temperature"] = temperature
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
        usage = data.get("usage") or {}
        _record_usage_sink(usage_sink, usage.get("input_tokens"), usage.get("output_tokens"))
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
                except json.JSONDecodeError as exc:
                    log_swallowed(__name__, "stream_sse_event", exc, level="warning")
                data_lines = []
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
        # event:/id:/retry: 等注释行忽略
    if data_lines:
        try:
            yield json.loads("\n".join(data_lines))
        except json.JSONDecodeError as exc:
            log_swallowed(__name__, "stream_sse_event", exc, level="warning")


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
