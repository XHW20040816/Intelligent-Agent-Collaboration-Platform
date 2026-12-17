"""subtasks.priority / subtasks.acceptance：把五元组真正落库。

意图转译五元组里的“优先级”和“验证条件”在提示词与基准 spec 之外还需要库列：
- priority 由 DAG 拓扑层隐式表达，SubTask 表没有列；
- acceptance 只出现在 pro/plan_audit.py 的受控基准结构里。
本迁移给 subtasks 增加显式 priority（1-5，默认 3）与 acceptance（JSON 字符串
列表），使规划字段可以随任务持久化、在任务详情中读出，并注入执行提示词。

Revision ID: c1d2e3f4a5b6
Revises: b4d5e6f7a8c9
Create Date: 2026-12-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c1d2e3f4a5b6"
down_revision: str | None = "b4d5e6f7a8c9"
branch_labels: str | None = None
depends_on: str | None = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_column("subtasks", "priority"):
        op.add_column(
            "subtasks",
            sa.Column("priority", sa.Integer(), nullable=False, server_default="3"),
        )
    if not _has_column("subtasks", "acceptance"):
        op.add_column("subtasks", sa.Column("acceptance", sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column("subtasks", "acceptance"):
        op.drop_column("subtasks", "acceptance")
    if _has_column("subtasks", "priority"):
        op.drop_column("subtasks", "priority")
