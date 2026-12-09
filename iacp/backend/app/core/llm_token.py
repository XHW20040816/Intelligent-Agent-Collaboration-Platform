"""Agent 调用后端 LLM 代理的短期任务令牌。

放在 core 层，避免 execution_engine / group_negotiation 为了签发令牌反向
依赖 api 层（core → api 会制造循环依赖与分层破坏）。
"""
from datetime import datetime, timedelta, timezone

from app.core import jwt_keys

TOKEN_TYPE = "agent_llm"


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
