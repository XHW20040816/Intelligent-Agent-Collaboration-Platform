"""dual runtime profile and pro persistence tables

实施方案阶段 1/3：
- tasks 增加 runtime_profile / engine_version / execution_id / state_version；
  存量数据回填为 flash（保持旧客户端行为），execution_id 由 task.id 派生；
- 新增 outbox_events / idempotency_records / pro_checkpoints 三张 Pro 专属表，
  不覆盖 Flash 的原版执行字段。

Revision ID: b1c2d3e4f5a6
Revises: a8b9c0d1e2f3
Create Date: 2026-12-04
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, None] = "a8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in [c["name"] for c in inspector.get_columns(table)]


def _has_table(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_index(table: str, name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return name in [i["name"] for i in inspector.get_indexes(table)]


def upgrade() -> None:
    # ── tasks 双档字段 ───────────────────────────────────────────────
    if not _has_column("tasks", "runtime_profile"):
        op.add_column(
            "tasks",
            sa.Column("runtime_profile", sa.String(16), nullable=False, server_default="flash"),
        )
        op.create_index("ix_tasks_runtime_profile", "tasks", ["runtime_profile"])
    if not _has_column("tasks", "engine_version"):
        op.add_column(
            "tasks",
            sa.Column(
                "engine_version", sa.String(32), nullable=False, server_default="flash-dag-v1"
            ),
        )
    if not _has_column("tasks", "state_version"):
        op.add_column(
            "tasks",
            sa.Column("state_version", sa.Integer(), nullable=False, server_default="0"),
        )
    if not _has_column("tasks", "execution_id"):
        op.add_column("tasks", sa.Column("execution_id", sa.String(64), nullable=True))
        # 存量任务全部回填：Flash 侧以 task.id 派生稳定执行 ID
        op.execute("UPDATE tasks SET execution_id = 'exec-' || id WHERE execution_id IS NULL")
        op.alter_column("tasks", "execution_id", existing_type=sa.String(64), nullable=False)
        op.create_index("ix_tasks_execution_id", "tasks", ["execution_id"], unique=True)

    # ── outbox_events ────────────────────────────────────────────────
    if not _has_table("outbox_events"):
        op.create_table(
            "outbox_events",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("event_id", sa.String(64), nullable=False),
            sa.Column("event_type", sa.String(64), nullable=False),
            sa.Column("event_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("aggregate_type", sa.String(32), nullable=False, server_default="task"),
            sa.Column("aggregate_id", sa.String(64), nullable=False),
            sa.Column("partition_key", sa.String(64), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("available_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.String(500), nullable=True),
            sa.Column("published_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_outbox_events_event_id", "outbox_events", ["event_id"], unique=True)
        op.create_index("ix_outbox_events_event_type", "outbox_events", ["event_type"])
        op.create_index("ix_outbox_events_aggregate_id", "outbox_events", ["aggregate_id"])
        op.create_index("ix_outbox_events_partition_key", "outbox_events", ["partition_key"])
        op.create_index("ix_outbox_events_status", "outbox_events", ["status"])
        op.create_index("ix_outbox_events_available_at", "outbox_events", ["available_at"])

    # ── idempotency_records ──────────────────────────────────────────
    if not _has_table("idempotency_records"):
        op.create_table(
            "idempotency_records",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("idempotency_key", sa.String(191), nullable=False),
            sa.Column("request_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("status", sa.String(16), nullable=False, server_default="processing"),
            sa.Column("result_ref", sa.JSON(), nullable=True),
            sa.Column("owner_id", sa.String(64), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
        )
        op.create_index(
            "ix_idempotency_records_idempotency_key",
            "idempotency_records",
            ["idempotency_key"],
            unique=True,
        )
        op.create_index("ix_idempotency_records_status", "idempotency_records", ["status"])
        op.create_index("ix_idempotency_records_owner_id", "idempotency_records", ["owner_id"])
        op.create_index("ix_idempotency_records_expires_at", "idempotency_records", ["expires_at"])

    # ── pro_checkpoints ──────────────────────────────────────────────
    if not _has_table("pro_checkpoints"):
        op.create_table(
            "pro_checkpoints",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("execution_id", sa.String(64), nullable=False),
            sa.Column("task_id", sa.String(64), nullable=False),
            sa.Column("state_version", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("graph_state", sa.JSON(), nullable=False),
            sa.Column(
                "engine_version",
                sa.String(32),
                nullable=False,
                server_default="pro-langgraph-v1",
            ),
        )
        op.create_index(
            "ix_pro_checkpoints_execution_id", "pro_checkpoints", ["execution_id"], unique=True
        )
        op.create_index("ix_pro_checkpoints_task_id", "pro_checkpoints", ["task_id"])


def downgrade() -> None:
    for table in ("pro_checkpoints", "idempotency_records", "outbox_events"):
        if _has_table(table):
            op.drop_table(table)

    if _has_column("tasks", "execution_id"):
        if _has_index("tasks", "ix_tasks_execution_id"):
            op.drop_index("ix_tasks_execution_id", table_name="tasks")
        op.drop_column("tasks", "execution_id")
    if _has_column("tasks", "state_version"):
        op.drop_column("tasks", "state_version")
    if _has_column("tasks", "engine_version"):
        op.drop_column("tasks", "engine_version")
    if _has_column("tasks", "runtime_profile"):
        if _has_index("tasks", "ix_tasks_runtime_profile"):
            op.drop_index("ix_tasks_runtime_profile", table_name="tasks")
        op.drop_column("tasks", "runtime_profile")
