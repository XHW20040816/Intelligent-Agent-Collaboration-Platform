"""add dispatch_attempts to tasks

执行进程崩溃后，看门狗把 running 任务重新投递（而不是直接判失败）。
本字段记录累计重投次数，超过上限才收敛为 failed，避免崩溃循环。

Revision ID: a8b9c0d1e2f3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a8b9c0d1e2f3'
down_revision: Union[str, None] = 'a7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_column("tasks", "dispatch_attempts"):
        op.add_column(
            "tasks",
            sa.Column("dispatch_attempts", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    if _has_column("tasks", "dispatch_attempts"):
        op.drop_column("tasks", "dispatch_attempts")
