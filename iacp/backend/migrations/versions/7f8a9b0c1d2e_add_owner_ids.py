"""add owner_id to projects/intents/tasks

多用户数据隔离：项目、意图、任务增加创建者 ID。
历史数据 owner_id 为 NULL，仅管理员可见。

Revision ID: 7f8a9b0c1d2e
Revises: 5c7d9e1f2a3b
Create Date: 2026-11-21
"""
from alembic import op
import sqlalchemy as sa


revision = "7f8a9b0c1d2e"
down_revision = "5c7d9e1f2a3b"
branch_labels = None
depends_on = None


TABLES = ("projects", "intents", "tasks")


def _existing_columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {col["name"] for col in inspector.get_columns(table)}


def _existing_indexes(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {idx["name"] for idx in inspector.get_indexes(table)}


def upgrade() -> None:
    for table in TABLES:
        if "owner_id" not in _existing_columns(table):
            op.add_column(table, sa.Column("owner_id", sa.String(), nullable=True))

        index_name = f"ix_{table}_owner_id"
        if index_name not in _existing_indexes(table):
            op.create_index(index_name, table, ["owner_id"])


def downgrade() -> None:
    for table in TABLES:
        index_name = f"ix_{table}_owner_id"
        if index_name in _existing_indexes(table):
            op.drop_index(index_name, table_name=table)
        if "owner_id" in _existing_columns(table):
            op.drop_column(table, "owner_id")
