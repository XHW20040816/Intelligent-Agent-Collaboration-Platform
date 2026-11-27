from sqlalchemy import Column, String, JSON, Integer
from app.models.base import Base, TimestampMixin


class Project(Base, TimestampMixin):
    __tablename__ = "projects"
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    owner_id = Column(String, nullable=True, index=True)  # 创建者用户 ID（NULL = 历史数据，仅管理员可见）
    files = Column(JSON, default=[])
    file_count = Column(Integer, default=0)
    total_size = Column(Integer, default=0)
