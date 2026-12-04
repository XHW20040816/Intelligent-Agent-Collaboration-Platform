from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


class Task(Base, TimestampMixin):
    __tablename__ = "tasks"
    intent_id = Column(String, ForeignKey("intents.id"), index=True)
    owner_id = Column(String, nullable=True, index=True)  # 创建者用户 ID
    dag_definition = Column(JSON)
    status = Column(String, default="pending")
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
    dependencies = Column(JSON, default=[])
    input_data = Column(JSON, default={})
    output_data = Column(JSON, nullable=True)
    error_message = Column(String, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    task = relationship("Task", back_populates="subtasks")
