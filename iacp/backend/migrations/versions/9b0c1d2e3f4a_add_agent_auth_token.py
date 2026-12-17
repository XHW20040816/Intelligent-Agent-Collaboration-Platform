"""add auth_token_enc to agents

Revision ID: 9b0c1d2e3f4a
Revises: 7f8a9b0c1d2e
Create Date: 2026-11-21
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '9b0c1d2e3f4a'
down_revision: Union[str, None] = '7f8a9b0c1d2e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    if not _has_column("agents", "auth_token_enc"):
        op.add_column(
            "agents",
            sa.Column("auth_token_enc", sa.String(), nullable=False, server_default=""),
        )


def downgrade() -> None:
    if _has_column("agents", "auth_token_enc"):
        op.drop_column("agents", "auth_token_enc")
