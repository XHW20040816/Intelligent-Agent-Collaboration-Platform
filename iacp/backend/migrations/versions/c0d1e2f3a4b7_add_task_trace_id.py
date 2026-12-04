"""add trace_id to tasks

实施方案 5.1 / 12.2：trace_id 跨 API、Kafka、Worker 与 Agent 全链路追踪，
任务创建时生成一次并写入所有事件信封与 Agent 调用契约。

Revision ID: c0d1e2f3a4b7
Revises: b1c2d3e4f5a6
Create Date: 2026-12-04
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c0d1e2f3a4b7"
down_revision: Union[str, None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_column("tasks", "trace_id"):
        op.add_column("tasks", sa.Column("trace_id", sa.String(64), nullable=True))
        op.create_index("ix_tasks_trace_id", "tasks", ["trace_id"])


def downgrade() -> None:
    if _has_column("tasks", "trace_id"):
        op.drop_index("ix_tasks_trace_id", table_name="tasks")
        op.drop_column("tasks", "trace_id")
