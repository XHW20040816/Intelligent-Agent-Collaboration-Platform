"""竞速文件冲突表。

Revision ID: e1f2a3b4c5d9
Revises: d0e1f2a3b4c8
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "e1f2a3b4c5d9"
down_revision = "d0e1f2a3b4c8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "race_conflicts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("subtask_id", sa.String(), nullable=False, server_default=""),
        sa.Column("agent_type", sa.String(length=60), nullable=False, server_default=""),
        sa.Column("path", sa.String(length=400), nullable=False),
        sa.Column("winner_agent_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("other_agent_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("resolution", sa.String(length=20), nullable=False, server_default="winner"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_race_conflicts_task_id", "race_conflicts", ["task_id"])
    op.create_index("ix_race_conflicts_status", "race_conflicts", ["status"])
    op.create_index("ix_race_conflicts_task_status", "race_conflicts", ["task_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_race_conflicts_task_status", table_name="race_conflicts")
    op.drop_index("ix_race_conflicts_status", table_name="race_conflicts")
    op.drop_index("ix_race_conflicts_task_id", table_name="race_conflicts")
    op.drop_table("race_conflicts")
