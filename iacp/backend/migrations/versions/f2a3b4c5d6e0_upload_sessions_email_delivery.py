"""分片上传会话与邮件投递日志表。

Revision ID: f2a3b4c5d6e0
Revises: e1f2a3b4c5d9
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "f2a3b4c5d6e0"
down_revision = "e1f2a3b4c5d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "upload_sessions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("total_size", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("total_chunks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_size", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("expected_sha256", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("received_chunks", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="uploading"),
        sa.Column("project_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("last_error", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_upload_sessions_owner_id", "upload_sessions", ["owner_id"])
    op.create_index("ix_upload_sessions_status", "upload_sessions", ["status"])
    op.create_index("ix_upload_sessions_owner_status", "upload_sessions", ["owner_id", "status"])

    op.create_table(
        "email_delivery_log",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("recipient", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="sent"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_error", sa.Text(), nullable=False),
        sa.Column("related_task_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_email_delivery_log_recipient", "email_delivery_log", ["recipient"])
    op.create_index("ix_email_delivery_log_status", "email_delivery_log", ["status"])
    op.create_index("ix_email_delivery_recipient_status", "email_delivery_log", ["recipient", "status"])


def downgrade() -> None:
    op.drop_index("ix_email_delivery_recipient_status", table_name="email_delivery_log")
    op.drop_index("ix_email_delivery_log_status", table_name="email_delivery_log")
    op.drop_index("ix_email_delivery_log_recipient", table_name="email_delivery_log")
    op.drop_table("email_delivery_log")
    op.drop_index("ix_upload_sessions_owner_status", table_name="upload_sessions")
    op.drop_index("ix_upload_sessions_status", table_name="upload_sessions")
    op.drop_index("ix_upload_sessions_owner_id", table_name="upload_sessions")
    op.drop_table("upload_sessions")
