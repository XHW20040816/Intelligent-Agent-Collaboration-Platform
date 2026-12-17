"""设备信誉、TOTP 恢复码与审计哈希链。

Revision ID: c9d0e1f2a3b6
Revises: b2c3d4e5f6a8
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "c9d0e1f2a3b6"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "device_trust",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("device_hash", sa.String(length=64), nullable=False),
        sa.Column("trust_score", sa.Float(), nullable=False, server_default="100"),
        sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_ip", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("last_seen_at", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_device_trust_device_hash", "device_trust", ["device_hash"], unique=True)

    op.create_table(
        "totp_recovery_codes",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_totp_recovery_codes_user_id", "totp_recovery_codes", ["user_id"])
    op.create_index("ix_recovery_user_used", "totp_recovery_codes", ["user_id", "used_at"])

    op.add_column("audit_logs", sa.Column("prev_hash", sa.String(length=64), nullable=False, server_default=""))
    op.add_column("audit_logs", sa.Column("hash", sa.String(length=64), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("audit_logs", "hash")
    op.drop_column("audit_logs", "prev_hash")
    op.drop_index("ix_recovery_user_used", table_name="totp_recovery_codes")
    op.drop_index("ix_totp_recovery_codes_user_id", table_name="totp_recovery_codes")
    op.drop_table("totp_recovery_codes")
    op.drop_index("ix_device_trust_device_hash", table_name="device_trust")
    op.drop_table("device_trust")
