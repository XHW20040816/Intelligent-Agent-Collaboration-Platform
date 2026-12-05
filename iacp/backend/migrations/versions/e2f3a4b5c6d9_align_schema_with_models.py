"""对齐模型与迁移：base_url 的 server_default，以及 intents.project_id 外键。

本地历史库由 create_all 建立，可能残留 intents.project_id 外键；模型与迁移
链从未声明该外键，导致从零迁移的生产库与本地库行为不一致、alembic check 报
差异。本迁移把历史库收敛到模型的口径（无外键），并把 server_default 补全。

Revision ID: e2f3a4b5c6d9
Revises: d1e2f3a4b5c8
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "e2f3a4b5c6d9"
down_revision: str | None = "d1e2f3a4b5c8"
branch_labels: str | None = None
depends_on: str | None = None


def _columns(table: str) -> list[dict]:
    return list(sa.inspect(op.get_bind()).get_columns(table))


def upgrade() -> None:
    # 模型声明 server_default=""（与初始迁移 5c7d9e1f2a3b 一致），
    # 历史库可能没有该默认值，alembic check 会报差异。
    col = next((c for c in _columns("agents") if c["name"] == "base_url"), None)
    if col is not None and col.get("default") is None:
        op.alter_column(
            "agents",
            "base_url",
            existing_type=sa.String(),
            server_default="",
            existing_nullable=False,
        )

    # 历史库若存在 intents.project_id 外键则删除，统一为"无外键约束"口径。
    inspector = sa.inspect(op.get_bind())
    for fk in inspector.get_foreign_keys("intents"):
        if "project_id" in (fk.get("constrained_columns") or []):
            with op.batch_alter_table("intents") as batch:
                batch.drop_constraint(fk["name"], type_="foreignkey")


def downgrade() -> None:
    # 不重建历史外键：模型本来就没有它，降级不应制造新的漂移。
    pass
