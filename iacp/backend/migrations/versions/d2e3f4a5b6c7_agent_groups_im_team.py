"""agent_groups / group_members / messages.group_id：IM 群聊式动态成团。

TEAM_MODE=im_group 时，Flash 执行面按 DAG 层建群：编排器只做群消息服务器
（路由、落库、轮次计数），Agent 经 /group/speak 用 LLM 自主表态、多轮协商，
形成群公约后绑定节点。本迁移新增群与成员两张表，并给 messages 增加
group_id / round 两列以支持群聊视图。

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d2e3f4a5b6c7"
down_revision: str | None = "c1d2e3f4a5b6"
branch_labels: str | None = None
depends_on: str | None = None


def _has_table(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_table("agent_groups"):
        op.create_table(
            "agent_groups",
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("task_id", sa.String(), nullable=False),
            sa.Column("initiator_id", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("round", sa.Integer(), nullable=False),
            sa.Column("max_rounds", sa.Integer(), nullable=False),
            sa.Column("charter", sa.JSON(), nullable=True),
            sa.Column("llm_calls", sa.Integer(), nullable=False),
            sa.Column("fallback_levels", sa.Integer(), nullable=False),
            sa.Column("closed_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_agent_groups_task_id", "agent_groups", ["task_id"])
        op.create_index("ix_agent_groups_status", "agent_groups", ["status"])

    if not _has_table("group_members"):
        op.create_table(
            "group_members",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("group_id", sa.String(), nullable=False),
            sa.Column("agent_id", sa.String(), nullable=False),
            sa.Column("role", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("speaks", sa.Integer(), nullable=False),
            sa.Column("last_action", sa.JSON(), nullable=True),
            sa.Column("joined_at", sa.DateTime(), nullable=True),
            sa.Column("left_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["group_id"], ["agent_groups.id"]),
            sa.ForeignKeyConstraint(["agent_id"], ["agents.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("group_id", "agent_id", name="uq_group_member"),
        )
        op.create_index("ix_group_members_group_id", "group_members", ["group_id"])

    if not _has_column("messages", "group_id"):
        op.add_column("messages", sa.Column("group_id", sa.String(), nullable=True))
        op.create_index("ix_messages_group_id", "messages", ["group_id"])
    if not _has_column("messages", "round"):
        op.add_column("messages", sa.Column("round", sa.Integer(), nullable=True))


def downgrade() -> None:
    if _has_column("messages", "round"):
        op.drop_column("messages", "round")
    if _has_column("messages", "group_id"):
        op.drop_index("ix_messages_group_id", table_name="messages")
        op.drop_column("messages", "group_id")
    if _has_table("group_members"):
        op.drop_index("ix_group_members_group_id", table_name="group_members")
        op.drop_table("group_members")
    if _has_table("agent_groups"):
        op.drop_index("ix_agent_groups_status", table_name="agent_groups")
        op.drop_index("ix_agent_groups_task_id", table_name="agent_groups")
        op.drop_table("agent_groups")
