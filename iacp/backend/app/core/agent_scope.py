"""Agent 归属作用域。

Agent 按 owner_id 隔离：普通用户只能看到自己的 Agent 与 owner_id 为 NULL 的
全局 Agent。执行链路上的候选查询必须统一走这里，避免只过滤 API 列表、
却在授标/协商/故障转移时扫到别人的 Agent。
"""
from __future__ import annotations

from sqlalchemy import or_

from app.models.agent import Agent


def agent_owner_scope(owner_id: str | None):
    """返回 SQLAlchemy 过滤条件：本人 Agent + 全局 Agent。

    owner_id 为空时只返回全局 Agent，宁可少派也不跨租户。
    """
    if owner_id:
        return or_(Agent.owner_id == owner_id, Agent.owner_id.is_(None))
    return Agent.owner_id.is_(None)


def agent_visible_to(agent, owner_id: str | None) -> bool:
    """执行期二次校验：这个 Agent 是否属于任务所有者（或为全局 Agent）。"""
    if agent is None:
        return False
    agent_owner = getattr(agent, "owner_id", None)
    if owner_id:
        return agent_owner in (None, owner_id)
    return agent_owner is None
