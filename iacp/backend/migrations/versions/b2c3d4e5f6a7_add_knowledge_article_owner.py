"""add owner_id to knowledge_articles

Revision ID: b2c3d4e5f6a7
Revises: 9b0c1d2e3f4a
Create Date: 2026-11-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2c3d4e5f6a7'
down_revision: Union[str, None] = '9b0c1d2e3f4a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    if not _has_column("knowledge_articles", "owner_id"):
        op.add_column(
            "knowledge_articles",
            sa.Column("owner_id", sa.String(), nullable=True),
        )
        op.create_index(
            "ix_knowledge_articles_owner_id",
            "knowledge_articles",
            ["owner_id"],
        )


def downgrade() -> None:
    if _has_column("knowledge_articles", "owner_id"):
        op.drop_index("ix_knowledge_articles_owner_id", table_name="knowledge_articles")
        op.drop_column("knowledge_articles", "owner_id")
