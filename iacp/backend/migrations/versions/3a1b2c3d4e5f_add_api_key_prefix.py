"""add api_key_prefix to agents

Revision ID: 3a1b2c3d4e5f
Revises: 2f6aeedcd263
Create Date: 2026-06-15
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3a1b2c3d4e5f'
down_revision: Union[str, None] = '2f6aeedcd263'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    """兼容已经被旧版启动逻辑手工 ALTER 过的数据库。"""
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    if not _has_column("agents", "api_key_prefix"):
        op.add_column(
            "agents",
            sa.Column("api_key_prefix", sa.String(), nullable=False, server_default=""),
        )


def downgrade() -> None:
    if _has_column("agents", "api_key_prefix"):
        op.drop_column("agents", "api_key_prefix")
