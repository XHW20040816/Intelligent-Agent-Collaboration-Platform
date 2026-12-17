"""add base_url / last_error to agents and project_id to intents

Revision ID: 5c7d9e1f2a3b
Revises: 3a1b2c3d4e5f
Create Date: 2026-11-21
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '5c7d9e1f2a3b'
down_revision: Union[str, None] = '3a1b2c3d4e5f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """兼容已经被旧版启动逻辑手工 ALTER 过的数据库。"""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def upgrade() -> None:
    if not _has_column("agents", "base_url"):
        op.add_column("agents", sa.Column("base_url", sa.String(), nullable=False, server_default=""))
    if not _has_column("agents", "last_error"):
        op.add_column("agents", sa.Column("last_error", sa.String(), nullable=True))
    if not _has_column("intents", "project_id"):
        op.add_column("intents", sa.Column("project_id", sa.String(), nullable=True))


def downgrade() -> None:
    if _has_column("intents", "project_id"):
        op.drop_column("intents", "project_id")
    if _has_column("agents", "last_error"):
        op.drop_column("agents", "last_error")
    if _has_column("agents", "base_url"):
        op.drop_column("agents", "base_url")
