"""为 refresh_tokens 增加轮换时间，支持轮换宽限期。

Revision ID: d1e2f3a4b5c8
Revises: c0d1e2f3a4b7
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d1e2f3a4b5c8"
down_revision: str | None = "c0d1e2f3a4b7"
branch_labels: str | None = None
depends_on: str | None = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(c["name"] == column for c in inspector.get_columns(table))


def upgrade() -> None:
    if not _has_column("refresh_tokens", "rotated_at"):
        op.add_column("refresh_tokens", sa.Column("rotated_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    if _has_column("refresh_tokens", "rotated_at"):
        op.drop_column("refresh_tokens", "rotated_at")
