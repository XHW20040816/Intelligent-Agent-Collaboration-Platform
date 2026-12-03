from sqlalchemy import JSON, Column, Integer, String

from app.models.base import Base, TimestampMixin


class Project(Base, TimestampMixin):
    __tablename__ = "projects"
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    owner_id = Column(String, nullable=True, index=True)  # 创建者用户 ID（NULL = 历史数据，仅管理员可见）
    files = Column(JSON, default=[])
    file_count = Column(Integer, default=0)
    total_size = Column(Integer, default=0)
    # ── 产物状态 ────────────────────────────────────────────────────
    # building：执行中，已有节点产物落盘
    # partial ：任务失败/取消，但已完成的节点产物保留（半成品，可用但不完整）
    # ready   ：任务全部完成且编译验证通过
    # broken  ：任务全部完成但编译验证未通过（文件都在，但"能跑"未成立）
    status = Column(String, default="ready", index=True)
    # 状态详情：完成/失败节点、失败原因、最近任务 ID 等
    status_detail = Column(JSON, default={})
    # 最近一次沙箱验证结果（compile/import/run 各阶段）
    verify = Column(JSON, default={})
