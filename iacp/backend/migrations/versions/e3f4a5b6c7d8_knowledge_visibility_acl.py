"""knowledge_articles 可见性 ACL 与内容指纹。

在原有的"按用户归属隔离"之上增加共享维度：

- ``visibility``：private / project / team / public；
- ``project_id``：visibility=project 时按项目所有权 + ``project_acls`` 判定成员；
- ``team``：visibility=team 时按同角色团队判定（系统无独立部门表，团队即角色）；
- ``content_hash``：规范化内容的 sha256，供重复/污染检测使用。

历史数据一律回填为 private（保持"只有本人可见"的既有行为），
content_hash 按同一口径（空白折叠后 sha256）回填。

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "e3f4a5b6c7d8"
down_revision: str | None = "d2e3f4a5b6c7"
branch_labels: str | None = None
depends_on: str | None = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return set()
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    existing = _columns("knowledge_articles")
    if not existing:
        return

    if "visibility" not in existing:
        op.add_column(
            "knowledge_articles",
            sa.Column(
                "visibility",
                sa.String(),
                nullable=False,
                server_default="private",
            ),
        )
        op.create_index(
            "ix_knowledge_articles_visibility",
            "knowledge_articles",
            ["visibility"],
        )
        op.execute("UPDATE knowledge_articles SET visibility = 'private'")

    if "project_id" not in existing:
        op.add_column(
            "knowledge_articles", sa.Column("project_id", sa.String(), nullable=True)
        )
        op.create_index(
            "ix_knowledge_articles_project_id",
            "knowledge_articles",
            ["project_id"],
        )

    if "team" not in existing:
        op.add_column(
            "knowledge_articles", sa.Column("team", sa.String(), nullable=True)
        )
        op.create_index("ix_knowledge_articles_team", "knowledge_articles", ["team"])

    if "content_hash" not in existing:
        op.add_column(
            "knowledge_articles",
            sa.Column("content_hash", sa.String(length=64), nullable=True),
        )
        op.create_index(
            "ix_knowledge_articles_content_hash",
            "knowledge_articles",
            ["content_hash"],
        )
        # 与应用侧 content_fingerprint 同口径：空白折叠后取 sha256
        op.execute(
            "UPDATE knowledge_articles SET content_hash = encode("
            "sha256(convert_to(btrim(regexp_replace(coalesce(content, ''), '\\s+', ' ', 'g')), 'UTF8')),"
            " 'hex')"
        )


def downgrade() -> None:
    existing = _columns("knowledge_articles")
    for column, index in (
        ("content_hash", "ix_knowledge_articles_content_hash"),
        ("team", "ix_knowledge_articles_team"),
        ("project_id", "ix_knowledge_articles_project_id"),
        ("visibility", "ix_knowledge_articles_visibility"),
    ):
        if column in existing:
            op.drop_index(index, table_name="knowledge_articles")
            op.drop_column("knowledge_articles", column)
