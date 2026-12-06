"""新用户注册时拷贝的默认智能体。

每个用户拥有独立的一份（doc/code/test/review 四个），名称固定为
DocAgent-01 / CodeAgent-01 / TestAgent-01 / ReviewAgent-01。模型、API Key、
base_url 一律留空，由该用户在 Agents 页面自行填写——平台不内置共享凭据，
也就不会出现"用了别人的密钥"的越权问题。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.schemas.agent import AgentStatus

DEFAULT_AGENTS: tuple[dict, ...] = (
    {
        "name": "DocAgent-01",
        "type": "doc",
        "description": "需求拆解与文档生成",
        "capabilities": ["document", "wiki"],
    },
    {
        "name": "CodeAgent-01",
        "type": "code",
        "description": "代码实现与缺陷修复",
        "capabilities": ["code", "refactor"],
    },
    {
        "name": "TestAgent-01",
        "type": "test",
        "description": "测试用例生成与执行验证",
        "capabilities": ["test"],
    },
    {
        "name": "ReviewAgent-01",
        "type": "review",
        "description": "代码审查与质量把关",
        "capabilities": ["review"],
    },
)


async def seed_default_agents(db: AsyncSession, owner_id: str) -> int:
    """为指定用户创建 4 个默认智能体；已有智能体时直接跳过。"""
    if not owner_id:
        return 0
    existing = await db.execute(
        select(Agent.id).where(Agent.owner_id == owner_id).limit(1)
    )
    if existing.first() is not None:
        return 0
    for item in DEFAULT_AGENTS:
        db.add(
            Agent(
                name=item["name"],
                type=item["type"],
                description=item["description"],
                capabilities=list(item["capabilities"]),
                model="",
                api_format="openai_chat",
                api_key_hash="",
                api_key_prefix="",
                base_url="",
                # 没有进程在跑，默认离线；等用户配好模型后再参与任务
                status=AgentStatus.OFFLINE.value,
                endpoint="",
                owner_id=owner_id,
            )
        )
    await db.flush()
    return len(DEFAULT_AGENTS)
