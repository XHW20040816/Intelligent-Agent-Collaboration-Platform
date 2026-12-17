"""IM 群聊式动态成团的群与成员模型。

一个任务对应一个群（AgentGroup），群内按 DAG 层逐个议题协商；GroupMember
记录每个 Agent 在群里的角色与最新状态。协商过程中的每条发言落在 messages
表（带 group_id / round），群结论写入 AgentGroup.charter。
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_group_id(task_id: str) -> str:
    """群 ID 由任务 ID 派生：一个任务一个群，重投/续跑复用同一个群。"""
    return f"grp-{task_id}"


class AgentGroup(Base, TimestampMixin):
    __tablename__ = "agent_groups"
    # 刻意不设自增/随机主键默认值：群 ID 必须由任务 ID 派生（见 new_group_id）
    id = Column(String, primary_key=True)
    task_id = Column(String, ForeignKey("tasks.id"), nullable=False, index=True)
    # 群主：建群与发议题的发起者。当前为编排器，它只做汇总，不替成员表态
    initiator_id = Column(String, nullable=False, default="orchestrator-01")
    # forming → negotiating → formed；任务结束时置为 closed
    status = Column(String, nullable=False, default="forming", index=True)
    # 群内累计发言轮次（跨层累加，前端据此展示"第几轮"）
    round = Column(Integer, nullable=False, default=0)
    max_rounds = Column(Integer, nullable=False, default=3)
    # 群公约：协议名、各层的分工、争议处理、共识程度与回退标注
    charter = Column(JSON, default=dict)
    # 成本审计：协商期间 Agent 为发言调用 LLM 的次数
    llm_calls = Column(Integer, nullable=False, default=0)
    # 走了集中式授标回退的层数，实验对照时用于剔除"名义协商"
    fallback_levels = Column(Integer, nullable=False, default=0)
    closed_at = Column(DateTime, nullable=True)

    members = relationship(
        "GroupMember", back_populates="group", lazy="selectin", cascade="all, delete-orphan"
    )


class GroupMember(Base):
    __tablename__ = "group_members"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id = Column(
        String, ForeignKey("agent_groups.id"), nullable=False, index=True
    )
    agent_id = Column(String, ForeignKey("agents.id"), nullable=False)
    # initiator / member
    role = Column(String, nullable=False, default="member")
    # invited / joined / declined / silent / left（每个议题开始时重新给机会）
    status = Column(String, nullable=False, default="invited")
    speaks = Column(Integer, nullable=False, default=0)
    last_action = Column(JSON, nullable=True)
    joined_at = Column(DateTime, nullable=True)
    left_at = Column(DateTime, nullable=True)

    group = relationship("AgentGroup", back_populates="members")

    __table_args__ = (UniqueConstraint("group_id", "agent_id", name="uq_group_member"),)
