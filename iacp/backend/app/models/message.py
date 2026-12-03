import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Column, DateTime, String

from app.models.base import Base


class Message(Base):
    __tablename__ = "messages"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    msg_id = Column(String, nullable=False)
    session_id = Column(String, nullable=False, index=True)
    sender_id = Column(String, nullable=False)
    receiver_id = Column(String, nullable=False)
    performative = Column(String, nullable=False)
    content = Column(JSON, default={})
    in_reply_to = Column(String, nullable=True)
    # 统一存 naive UTC，避免 asyncpg 对 aware datetime 绑定报错
    timestamp = Column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )
