import uuid

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


def new_execution_id() -> str:
    """一次逻辑执行的稳定标识：进程重启与重投都复用它。"""
    return f"exec-{uuid.uuid4().hex}"


class Task(Base, TimestampMixin):
    __tablename__ = "tasks"
    intent_id = Column(String, ForeignKey("intents.id"), index=True)
    owner_id = Column(String, nullable=True, index=True)  # 创建者用户 ID
    dag_definition = Column(JSON)
    status = Column(String, default="pending")
    # 双执行面：创建时固定，生命周期内不可修改（flash=A 原版 DAG，pro=LangGraph）
    runtime_profile = Column(
        String(16), nullable=False, default="flash", server_default="flash", index=True
    )
    # 一次执行内固定的实现版本，用于复现与兼容判断
    engine_version = Column(
        String(32), nullable=False, default="flash-dag-v1", server_default="flash-dag-v1"
    )
    # 逻辑执行 ID：Flash 执行关联 / Pro Checkpoint 关联，重投不变
    execution_id = Column(
        String(64),
        nullable=False,
        default=new_execution_id,
        index=True,
        unique=True,
    )
    # 单调递增的业务状态版本：前端据此丢弃旧消息，Pro 据此对账
    state_version = Column(Integer, nullable=False, default=0, server_default="0")
    # 全链路追踪 ID：跨 API、事件、Worker 与 Agent 调用，创建时生成一次
    trace_id = Column(String(64), nullable=True, index=True)
    # 执行进程崩溃后被看门狗重新投递的次数；超过上限则收敛为 failed，避免崩溃循环
    dispatch_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    subtasks = relationship("SubTask", back_populates="task", lazy="selectin")


class SubTask(Base, TimestampMixin):
    __tablename__ = "subtasks"
    task_id = Column(String, ForeignKey("tasks.id"), index=True)
    agent_id = Column(String, ForeignKey("agents.id"), nullable=True)
    node_id = Column(String, nullable=True)
    description = Column(String)
    status = Column(String, default="pending")
    # 显式优先级（1-5，5 最高）：拓扑层决定并行边界，层内按它排序。
    # nullable 必须与迁移一致（c1d2e3f4a5b6 里是 NOT NULL）：否则 ORM 允许写
    # None、到 DB 才报错，而且 autogenerate 每次都会生成一条无意义的 modify_nullable。
    priority = Column(Integer, nullable=False, default=3, server_default="3")
    # 该节点的验收条件；随任务落库，执行时注入提示词供节点自检。
    acceptance = Column(JSON, default=list)
    dependencies = Column(JSON, default=[])
    input_data = Column(JSON, default={})
    output_data = Column(JSON, nullable=True)
    error_message = Column(String, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    task = relationship("Task", back_populates="subtasks")
