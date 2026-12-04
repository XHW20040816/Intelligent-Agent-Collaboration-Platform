"""Pro 执行面的持久化契约：Outbox、幂等记录与 LangGraph Checkpoint。

设计约束（对应实施方案 5.3 / 8.2 / 8.3）：
- PostgreSQL 是业务事实源，Outbox 与业务状态同事务提交；
- Checkpoint 只存图状态，不替代 Task/SubTask 查询；
- 幂等记录以稳定业务键去重，重放不产生重复副作用。
"""
from sqlalchemy import JSON, Column, DateTime, Integer, String

from app.models.base import Base, TimestampMixin


class OutboxEvent(Base, TimestampMixin):
    """Pro 领域事件发件箱。Relay 扫描 pending 行发到 Kafka/本地总线。"""

    __tablename__ = "outbox_events"
    event_id = Column(String(64), unique=True, nullable=False, index=True)
    event_type = Column(String(64), nullable=False, index=True)
    event_version = Column(Integer, nullable=False, default=1, server_default="1")
    aggregate_type = Column(String(32), nullable=False, default="task", server_default="task")
    aggregate_id = Column(String(64), nullable=False, index=True)
    # Kafka 分区键固定为 task_id / 知识聚合 ID
    partition_key = Column(String(64), nullable=False, index=True)
    payload = Column(JSON, nullable=False, default=dict)
    # pending / published / failed
    status = Column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    retry_count = Column(Integer, nullable=False, default=0, server_default="0")
    available_at = Column(DateTime, nullable=True, index=True)
    last_error = Column(String(500), nullable=True)
    published_at = Column(DateTime, nullable=True)


class IdempotencyRecord(Base, TimestampMixin):
    """稳定业务键去重：execution_id + node_id + invocation_seq。"""

    __tablename__ = "idempotency_records"
    idempotency_key = Column(String(191), unique=True, nullable=False, index=True)
    request_hash = Column(String(64), nullable=False, default="")
    # processing / completed / failed
    status = Column(String(16), nullable=False, default="processing", index=True)
    result_ref = Column(JSON, nullable=True)
    owner_id = Column(String(64), nullable=True, index=True)
    expires_at = Column(DateTime, nullable=True, index=True)


class ProCheckpoint(Base, TimestampMixin):
    """每个 execution_id 的最新有效图状态（恢复依据，不直接暴露给前端）。"""

    __tablename__ = "pro_checkpoints"
    execution_id = Column(String(64), unique=True, nullable=False, index=True)
    task_id = Column(String(64), nullable=False, index=True)
    state_version = Column(Integer, nullable=False, default=0, server_default="0")
    graph_state = Column(JSON, nullable=False, default=dict)
    engine_version = Column(String(32), nullable=False, default="pro-langgraph-v1")
