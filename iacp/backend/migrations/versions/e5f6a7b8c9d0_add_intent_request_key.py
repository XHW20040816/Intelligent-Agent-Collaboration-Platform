"""意图提交幂等键：让重复提交不再重复扣 LLM 费用。

`POST /intents` 同步解析意图（LLM 120s × 2 次重试），而前端 180s 就超时。
用户刷新再点一次，过去会再建一个 Intent + Project 并再调一次 LLM。
客户端带 `Idempotency-Key`，服务端把它落到 intents.request_key，
以 (owner_id, request_key) 唯一索引保证"同一次提交只解析一次"。

存在数据库而不是 Redis：单 worker 重启后幂等状态也必须有效，否则进程一重启
用户重试仍然会重复扣费。

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa


revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {col["name"] for col in inspector.get_columns(table)}


def _indexes(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {idx["name"] for idx in inspector.get_indexes(table)}


def upgrade() -> None:
    if "request_key" not in _columns("intents"):
        op.add_column("intents", sa.Column("request_key", sa.String(), nullable=True))
    if "uq_intents_owner_request_key" not in _indexes("intents"):
        # 以显式名称建唯一约束：request_key 单列 index=True 只允许重复，
        # 挡不住并发的两次相同提交。
        op.create_index(
            "uq_intents_owner_request_key",
            "intents",
            ["owner_id", "request_key"],
            unique=True,
        )


def downgrade() -> None:
    if "uq_intents_owner_request_key" in _indexes("intents"):
        op.drop_index("uq_intents_owner_request_key", table_name="intents")
    if "request_key" in _columns("intents"):
        op.drop_column("intents", "request_key")
