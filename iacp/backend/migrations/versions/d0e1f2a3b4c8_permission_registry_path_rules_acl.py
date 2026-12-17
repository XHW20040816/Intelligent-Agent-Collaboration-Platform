"""权限点登记、路径规则与项目资源 ACL。

Revision ID: d0e1f2a3b4c8
Revises: c9d0e1f2a3b6
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "d0e1f2a3b4c8"
down_revision = "c9d0e1f2a3b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "permission_points",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("resource", sa.String(length=60), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_permission_points_key", "permission_points", ["key"], unique=True)

    op.create_table(
        "path_rules",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("prefix", sa.String(length=160), nullable=False),
        sa.Column("method_scope", sa.String(length=10), nullable=False, server_default="ALL"),
        sa.Column("permission", sa.String(length=80), nullable=False, server_default=""),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_path_rules_prefix", "path_rules", ["prefix"])

    op.create_table(
        "project_acls",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("grantee_type", sa.String(length=10), nullable=False, server_default="user"),
        sa.Column("grantee_id", sa.String(length=80), nullable=False, server_default=""),
        sa.Column("perm", sa.String(length=10), nullable=False, server_default="read"),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_project_acls_project_id", "project_acls", ["project_id"])
    op.create_index("ix_acl_project_grantee", "project_acls", ["project_id", "grantee_type", "grantee_id"])


def downgrade() -> None:
    op.drop_index("ix_acl_project_grantee", table_name="project_acls")
    op.drop_index("ix_project_acls_project_id", table_name="project_acls")
    op.drop_table("project_acls")
    op.drop_index("ix_path_rules_prefix", table_name="path_rules")
    op.drop_table("path_rules")
    op.drop_index("ix_permission_points_key", table_name="permission_points")
    op.drop_table("permission_points")
