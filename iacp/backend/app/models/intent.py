from sqlalchemy import JSON, Column, Float, Index, String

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
    # 提交幂等键：同一用户对同一份需求重复点击时复用首次结果，不重复调 LLM。
    # 与 (owner_id, request_key) 上的唯一索引配套；NULL 表示旧数据/未带键的提交。
    # 不设单列 index：生产建库由迁移 e5f6a7b8c9d0 只建复合唯一索引，单列索引
    # 挡不住并发重复提交，且与迁移口径不一致（会让 alembic check 报差异）。
    request_key = Column(String, nullable=True)

    # 与迁移 e5f6a7b8c9d0 中的唯一索引同名同义：create_all（测试/建库）
    # 和 alembic upgrade（生产）必须得到同一套约束。
    __table_args__ = (
        Index("uq_intents_owner_request_key", "owner_id", "request_key", unique=True),
    )
