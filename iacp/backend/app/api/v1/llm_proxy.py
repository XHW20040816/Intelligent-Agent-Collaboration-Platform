"""Agent 专用 LLM 代理。

Pro 档不再把厂商 api_key 放进 IoA 信封下发到 Agent，而是发一个短期的任务令牌；
Agent 用令牌调用本接口，由后端解密已注册的模型凭据并完成调用。这样 Agent
进程、HTTP 传输和 Agent 内存里都不会出现厂商密钥。
"""
import json
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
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


class ChatRequest(BaseModel):
    messages: list[dict] = Field(..., min_length=1)
    temperature: float = 0.3

    @field_validator("messages")
    @classmethod
    def _validate_message_count(cls, value: list[dict]) -> list[dict]:
        limit = settings.agent_llm_proxy_max_messages
        if len(value) > limit:
            raise ValueError(f"messages 数量超过上限 {limit} 条")
        return value

    @model_validator(mode="after")
    def _validate_message_size(self) -> "ChatRequest":
        limit = settings.agent_llm_proxy_max_chars
        total = 0
        for message in self.messages:
            length = _content_length(message.get("content"))
            if length > limit:
                raise ValueError(f"单条消息 content 超过 {limit} 字符上限")
            total += length
        if total > limit:
            raise ValueError(f"messages 总字符数超过 {limit} 字符上限")
        return self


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

    config = await resolve_registered_agent_config(db)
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
