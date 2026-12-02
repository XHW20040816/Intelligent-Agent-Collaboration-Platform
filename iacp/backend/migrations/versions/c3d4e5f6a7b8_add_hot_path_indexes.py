"""add hot-path indexes

执行引擎与消息查询的关键过滤列此前没有索引，均依赖全表扫描：
- subtasks.task_id：每个子任务结束/构建上下文/保存产物都要按 task_id 查询；
- tasks.intent_id：按意图查任务、删除意图时级联查询；
- messages.session_id：按会话查消息历史，messages 是增长最快的表。

PostgreSQL 不会为外键自动建索引，数据量上来后这些查询会线性变慢。

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa


revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


INDEXES = (
    ("ix_subtasks_task_id", "subtasks", ["task_id"]),
    ("ix_tasks_intent_id", "tasks", ["intent_id"]),
    ("ix_messages_session_id", "messages", ["session_id"]),
)


def _existing_indexes(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {idx["name"] for idx in inspector.get_indexes(table)}


def upgrade() -> None:
    for name, table, columns in INDEXES:
        if name not in _existing_indexes(table):
            op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _ in INDEXES:
        if name in _existing_indexes(table):
            op.drop_index(name, table_name=table)
