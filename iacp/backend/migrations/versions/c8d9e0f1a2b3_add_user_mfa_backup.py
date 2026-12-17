"""用户备用验证器字段。

第二个 TOTP 认证器（备用设备）：主验证器丢失时仍可登录，且不像恢复码
那样会耗尽。列可空，存量用户不受影响。

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
"""
from alembic import op
import sqlalchemy as sa

revision = "c8d9e0f1a2b3"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("mfa_backup_secret", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "mfa_backup_secret")