"""项目 ACL 增加生效窗口与操作白名单。

只有 read/write/manage 三层级别 + expires_at 时无法表达
"只允许改文件、不能删项目"或"下周才生效"这类细粒度临时授权。
新增两列均可空，存量授权行为不变（窗口为空=一直有效，白名单为空=全量）。

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
"""
from alembic import op
import sqlalchemy as sa

revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "project_acls",
        sa.Column("not_before", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "project_acls",
        sa.Column("actions", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("project_acls", "actions")
    op.drop_column("project_acls", "not_before")