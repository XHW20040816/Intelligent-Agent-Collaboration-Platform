"""teams / users.team_id / knowledge_articles.team_id：团队维度改用独立主体。

上一版迁移（e3f4a5b6c7d8）把 knowledge_articles.team 存成"所有者角色名"，
于是 visibility=team 实际等价于"同角色全员可见"，且角色变更后历史条目的
可见范围会跟着漂移。本迁移引入 teams 表与 team_id 外键列，把共享范围交给
组织结构，与权限角色解耦。

历史数据：旧 team 列存的是角色名，无法可靠映射到新团队，因此
visibility=team 的条目一律降级为 private（宁可少共享，不可错共享），
由所有者重新选择团队后再开放。

Revision ID: f7a8b9c0d1e2
Revises: e3f4a5b6c7d8
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "f7a8b9c0d1e2"
down_revision: str | None = "e3f4a5b6c7d8"
branch_labels: str | None = None
depends_on: str | None = None


def _inspect():
    return sa.inspect(op.get_bind())


def _has_table(table: str) -> bool:
    return table in _inspect().get_table_names()


def _has_column(table: str, column: str) -> bool:
    inspector = _inspect()
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def _has_index(table: str, index: str) -> bool:
    inspector = _inspect()
    if table not in inspector.get_table_names():
        return False
    return index in {i["name"] for i in inspector.get_indexes(table)}


def upgrade() -> None:
    if not _has_table("teams"):
        op.create_table(
            "teams",
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("name"),
        )

    if not _has_column("users", "team_id"):
        op.add_column("users", sa.Column("team_id", sa.String(), nullable=True))
        op.create_index("ix_users_team_id", "users", ["team_id"])

    if not _has_column("knowledge_articles", "team_id"):
        op.add_column(
            "knowledge_articles", sa.Column("team_id", sa.String(), nullable=True)
        )
        op.create_index(
            "ix_knowledge_articles_team_id", "knowledge_articles", ["team_id"]
        )

    # 旧 team 列存的是角色名，无法安全映射到新团队：团队可见一律收回私有
    if _has_column("knowledge_articles", "team"):
        op.execute(
            "UPDATE knowledge_articles SET visibility = 'private' "
            "WHERE visibility = 'team'"
        )
        if _has_index("knowledge_articles", "ix_knowledge_articles_team"):
            op.drop_index("ix_knowledge_articles_team", table_name="knowledge_articles")
        op.drop_column("knowledge_articles", "team")


def downgrade() -> None:
    if not _has_column("knowledge_articles", "team"):
        op.add_column(
            "knowledge_articles", sa.Column("team", sa.String(), nullable=True)
        )
        op.create_index(
            "ix_knowledge_articles_team", "knowledge_articles", ["team"]
        )
        # 回退时用当前团队名近似还原旧的"角色名"语义
        op.execute(
            "UPDATE knowledge_articles SET team = ("
            "SELECT teams.name FROM teams WHERE teams.id = knowledge_articles.team_id"
            ") WHERE visibility = 'team'"
        )

    if _has_column("knowledge_articles", "team_id"):
        if _has_index("knowledge_articles", "ix_knowledge_articles_team_id"):
            op.drop_index(
                "ix_knowledge_articles_team_id", table_name="knowledge_articles"
            )
        op.drop_column("knowledge_articles", "team_id")

    if _has_column("users", "team_id"):
        if _has_index("users", "ix_users_team_id"):
            op.drop_index("ix_users_team_id", table_name="users")
        op.drop_column("users", "team_id")

    if _has_table("teams"):
        op.drop_table("teams")
