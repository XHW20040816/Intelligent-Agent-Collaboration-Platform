"""Agent 专用 LLM 代理。

Pro 档不再把厂商 api_key 放进 IoA 信封下发到 Agent，而是发一个短期的任务令牌；
Agent 用令牌调用本接口，由后端解密已注册的模型凭据并完成调用。这样 Agent
进程、HTTP 传输和 Agent 内存里都不会出现厂商密钥。

两个入口，差别只在协议外壳：

- ``POST /llm/chat``：平台自己的简化协议（``{messages, temperature}`` →
  ``{content}``），Agent 的单次调用走这里；
- ``POST /llm/v1/chat/completions``：OpenAI 兼容壳，给**必须按标准协议说话**的
  框架用（CrewAI → litellm）。没有这层，CrewAI 在代理模式下就构造不出 LLM，
  只能整体回退单次调用——功能看着正常，多阶段流水线一次都不跑。
"""
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.config import settings
from app.core import jwt_keys
from app.core.llm_client import (
    chat_completion_with_config,
    resolve_registered_agent_config,
)
from app.core.redis_client import (
    RateLimitBackendUnavailable,
    rate_limit_count,
    rate_limit_incr,
)

router = APIRouter(prefix="/llm", tags=["llm-proxy"])

TOKEN_TYPE = "agent_llm"

RATE_LIMIT_WINDOW_SECONDS = 60


def create_agent_llm_token(task_id: str, agent_id: str, ttl_seconds: int) -> str:
    """签发短期任务令牌：只允许调用 LLM 代理，不能访问其他接口。"""
    now = datetime.now(timezone.utc)
    return jwt_keys.encode(
        {
            "type": TOKEN_TYPE,
            "sub": task_id,
            "agent_id": agent_id,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
        }
    )


def _content_length(content: object) -> int:
    """估算单条消息长度：字符串直接计数，多模态结构按 JSON 序列化后的长度计算。"""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False, default=str))


def _validate_message_budget(messages: list[dict]) -> list[dict]:
    """条数与字符数上限：这些消息会被原样送进模型，超限就是成本与超时风险。"""
    limit_count = settings.agent_llm_proxy_max_messages
    if len(messages) > limit_count:
        raise ValueError(f"messages 数量超过上限 {limit_count} 条")
    limit = settings.agent_llm_proxy_max_chars
    total = 0
    for message in messages:
        length = _content_length(message.get("content"))
        if length > limit:
            raise ValueError(f"单条消息 content 超过 {limit} 字符上限")
        total += length
    if total > limit:
        raise ValueError(f"messages 总字符数超过 {limit} 字符上限")
    return messages


class ChatRequest(BaseModel):
    messages: list[dict] = Field(..., min_length=1)
    temperature: float = 0.3

    @field_validator("messages")
    @classmethod
    def _check_messages(cls, value: list[dict]) -> list[dict]:
        return _validate_message_budget(value)


class OpenAICompatRequest(BaseModel):
    """OpenAI ``/chat/completions`` 的请求体，只取本代理用得上的字段。

    CrewAI 底层是 litellm，按标准协议发 ``model`` / ``messages`` /
    ``temperature``。工具调用、结构化输出这类字段本代理**不转发**：静默丢弃
    会让调用方以为模型真的用了工具，所以出现即 400（见下面的白名单检查）。
    """

    model_config = ConfigDict(extra="allow")

    model: str = ""
    messages: list[dict] = Field(..., min_length=1)
    temperature: float = 0.3
    stream: bool = False

    @field_validator("messages")
    @classmethod
    def _check_messages(cls, value: list[dict]) -> list[dict]:
        return _validate_message_budget(value)


# 这些字段一旦带上就说明调用方期待"代理替你转发工具/结构化输出"，
# 而本接口只做纯文本补全，直接拒绝比假装成功安全。
UNSUPPORTED_OPENAI_FIELDS = ("tools", "functions", "tool_choice", "response_format")


def _verify_task_token(token: str) -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="missing task token")
    try:
        payload = jwt_keys.decode(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="task token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="invalid task token")
    if payload.get("type") != TOKEN_TYPE:
        raise HTTPException(status_code=401, detail="invalid task token type")
    return payload


async def _enforce_rate_limit(agent_id: str) -> None:
    """按 Agent 做每分钟限流；Redis 不可用时跳过，避免拖垮所有调用。"""
    limit = settings.agent_llm_proxy_max_requests_per_minute
    if limit <= 0:
        return
    key = f"llm_proxy:{agent_id}"
    try:
        used = await rate_limit_count(key, RATE_LIMIT_WINDOW_SECONDS)
        if used >= limit:
            raise HTTPException(status_code=429, detail="模型调用过于频繁，请稍后重试")
        await rate_limit_incr(key, RATE_LIMIT_WINDOW_SECONDS)
    except RateLimitBackendUnavailable as exc:
        # fail-closed：Redis 故障时跳过限流会让 Agent 无限调用模型、成本失控，
        # 与提交限流（submit_limits）的策略保持一致。
        logger.error(f"[LLMProxy] Agent {agent_id} 限流后端不可用，拒绝调用: {exc}")
        raise HTTPException(status_code=503, detail="模型调用限流服务暂不可用，请稍后重试")


async def _resolve_proxy_config(db, agent_id: str):
    """令牌里的 agent_id 决定用哪套模型配置；取不到才回退"该 Agent 主人的"配置。

    只校验 type 就按"第一个注册的模型"调用，会让任一被攻破的低成本 Agent
    借用后端最贵的模型，绕过"便宜 Agent 配便宜模型"的成本策略。
    回退范围也按 owner 限定：不会落到别的用户注册的智能体上。
    """
    owner_id: str | None = None
    if agent_id and db is not None:
        from app.models.agent import Agent

        agent = await db.get(Agent, agent_id)
        owner_id = agent.owner_id if agent else None
    if agent_id:
        try:
            from app.core.llm_client import resolve_agent_config_by_id

            bound = await resolve_agent_config_by_id(
                db, agent_id, owner_id=owner_id or None
            )
        except Exception:  # noqa: BLE001 - 取不到就按默认配置继续
            bound = None
        if bound is not None:
            return bound
    return await resolve_registered_agent_config(db, owner_id=owner_id or None)


@router.post("/chat")
async def agent_chat(
    data: ChatRequest,
    x_agent_task_token: str = Header(default="", alias="X-Agent-Task-Token"),
    db: AsyncSession = Depends(get_db),
):
    """使用后端注册的模型配置完成一次对话调用，不向调用方暴露 api_key。"""
    payload = _verify_task_token(x_agent_task_token.strip())
    task_id = str(payload.get("sub") or "")
    agent_id = str(payload.get("agent_id") or "")
    if agent_id:
        await _enforce_rate_limit(agent_id)

    config = await _resolve_proxy_config(db, agent_id)
    if config is None:
        raise HTTPException(status_code=503, detail="后端尚未注册可用的模型配置")

    try:
        content = await chat_completion_with_config(
            config,
            data.messages,
            temperature=data.temperature,
            profile="flash",
        )
    except Exception as exc:  # noqa: BLE001 - 详细原因只进服务端日志
        logger.opt(exception=exc).error(
            f"[LLMProxy] Agent {agent_id} 任务 {task_id} 调用模型失败"
        )
        raise HTTPException(status_code=502, detail="模型调用失败，请稍后重试")

    return {"content": content, "model": config.model}


def _bearer_token(authorization: str) -> str:
    value = (authorization or "").strip()
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return ""


@router.post("/v1/chat/completions")
async def agent_chat_completions(
    data: OpenAICompatRequest,
    authorization: str = Header(default=""),
    x_agent_task_token: str = Header(default="", alias="X-Agent-Task-Token"),
    db: AsyncSession = Depends(get_db),
):
    """OpenAI 兼容入口：给必须按标准协议说话的框架用（CrewAI → litellm）。

    令牌两种带法都收：``Authorization: Bearer <任务令牌>``（litellm 只认这个）
    与 ``X-Agent-Task-Token``（平台自己的客户端）。
    """
    if data.stream:
        raise HTTPException(status_code=400, detail="本代理不支持流式响应（stream=true）")
    extras = data.model_extra or {}
    present = [name for name in UNSUPPORTED_OPENAI_FIELDS if extras.get(name)]
    if present:
        raise HTTPException(
            status_code=400,
            detail=f"本代理只做纯文本补全，不转发这些字段: {', '.join(present)}",
        )

    payload = _verify_task_token(_bearer_token(authorization) or x_agent_task_token.strip())
    task_id = str(payload.get("sub") or "")
    agent_id = str(payload.get("agent_id") or "")
    if agent_id:
        await _enforce_rate_limit(agent_id)

    config = await _resolve_proxy_config(db, agent_id)
    if config is None:
        raise HTTPException(status_code=503, detail="后端尚未注册可用的模型配置")

    try:
        content = await chat_completion_with_config(
            config,
            data.messages,
            temperature=data.temperature,
            profile="flash",
        )
    except Exception as exc:  # noqa: BLE001 - 详细原因只进服务端日志
        logger.opt(exception=exc).error(
            f"[LLMProxy] Agent {agent_id} 任务 {task_id} 兼容端点调用模型失败"
        )
        raise HTTPException(status_code=502, detail="模型调用失败，请稍后重试")

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": config.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
                "logprobs": None,
            }
        ],
        # 不在这里估算 token 数：真实用量由后端日志链路统计，这里填 0 只是为了
        # 让 litellm 的解析不因缺字段报错。客户端据此显示的成本会是 0。
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
