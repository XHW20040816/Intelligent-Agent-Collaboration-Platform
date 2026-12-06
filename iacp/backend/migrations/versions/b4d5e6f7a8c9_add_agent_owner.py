"""agents.owner_id：智能体按用户隔离。

需求：新用户注册后默认拥有 DocAgent-01 / CodeAgent-01 / TestAgent-01 /
ReviewAgent-01 四个智能体，模型与密钥由本人配置；用户还能自行新增。
此前 agents 是全局表，所有人看到的是同一份配置。

owner_id 可空：NULL 表示系统内置或进程自注册的全局智能体（仅管理员可见），
已有数据保持 NULL，不影响现网 Agent 心跳与调度。

Revision ID: b4d5e6f7a8c9
Revises: a3c4d5e6f7b8
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b4d5e6f7a8c9"
down_revision: str | None = "a3c4d5e6f7b8"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("owner_id", sa.String(), nullable=True))
    op.create_index("ix_agents_owner_id", "agents", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_agents_owner_id", table_name="agents")
    op.drop_column("agents", "owner_id")
