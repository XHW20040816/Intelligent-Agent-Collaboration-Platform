from sqlalchemy import Column, String, JSON, Text, Index
from app.models.base import Base, TimestampMixin


class RaceConflict(Base, TimestampMixin):
    """竞速合并中的文件级冲突：同一路径在不同候选里内容不同。

    胜出者内容默认保留（resolution=winner），冲突事件在此留痕，管理员
    可在冲突裁决接口里改选其他候选内容或标记人工处理。
    """
    __tablename__ = "race_conflicts"
    task_id = Column(String, nullable=False, index=True)
    subtask_id = Column(String, nullable=False, default="")
    agent_type = Column(String(60), nullable=False, default="")
    path = Column(String(400), nullable=False)
    winner_agent_id = Column(String(64), nullable=False, default="")
    other_agent_id = Column(String(64), nullable=False, default="")
    resolution = Column(String(20), nullable=False, default="winner")
    status = Column(String(20), nullable=False, default="pending", index=True)
    detail = Column(JSON, nullable=False, default={})

    __table_args__ = (
        Index("ix_race_conflicts_task_status", "task_id", "status"),
    )
