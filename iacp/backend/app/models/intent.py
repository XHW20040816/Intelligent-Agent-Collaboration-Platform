from sqlalchemy import Column, String, JSON, Float
from app.models.base import Base, TimestampMixin


class Intent(Base, TimestampMixin):
    __tablename__ = "intents"
    user_input = Column(String, nullable=False)
    parsed = Column(JSON)
    intent_type = Column(String)
    status = Column(String, default="parsing")
    confidence = Column(Float)
    semantic_context = Column(JSON, nullable=True)
    # 关联项目 ID（迁移以独立列添加，未建立外键约束以兼容 SQLite）
    project_id = Column(String, nullable=True)
    owner_id = Column(String, nullable=True, index=True)  # 创建者用户 ID
