"""users.token_version：改密后立即作废旧 access token。

改密/重置密码此前只吊销 refresh token，泄露出去的 access token 仍能用满
15 分钟；账号被禁用却是立即生效。加一列会话版本号，签发时写进 JWT 的 tv
声明，中间件每次查库比对，不一致直接 401。

Revision ID: a3c4d5e6f7b8
Revises: e2f3a4b5c6d9
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "a3c4d5e6f7b8"
down_revision: str | None = "e2f3a4b5c6d9"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
