"""add last_task_finished_at to agents

自动缩容此前用 last_heartbeat 判断空闲，但正常 Agent 会持续续心跳，
"在线且 30 分钟没有心跳"不会出现，缩容长期不触发。
本迁移新增独立的任务结束时间字段作为空闲判据。

Revision ID: a7b8c9d0e1f2
Revises: f2a3b4c5d6e0
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7b8c9d0e1f2'
down_revision: Union[str, None] = 'f2a3b4c5d6e0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_column("agents", "last_task_finished_at"):
        op.add_column("agents", sa.Column("last_task_finished_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    if _has_column("agents", "last_task_finished_at"):
        op.drop_column("agents", "last_task_finished_at")
