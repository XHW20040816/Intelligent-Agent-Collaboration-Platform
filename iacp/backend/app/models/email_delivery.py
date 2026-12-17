from sqlalchemy import Column, Index, Integer, String, Text

from app.models.base import Base, TimestampMixin


class EmailDeliveryLog(Base, TimestampMixin):
    """邮件投递留痕：重试次数、终态与失败原因（退信可据此清洗收件人）。"""
    __tablename__ = "email_delivery_log"
    recipient = Column(String(255), nullable=False, index=True)
    subject = Column(String(500), nullable=False, default="")
    # sent / bounced / failed / skipped（skipped：限流、未启用或地址非法）
    status = Column(String(20), nullable=False, default="sent", index=True)
    attempts = Column(Integer, nullable=False, default=1)
    last_error = Column(Text, nullable=False, default="")
    related_task_id = Column(String(64), nullable=False, default="")

    __table_args__ = (
        Index("ix_email_delivery_recipient_status", "recipient", "status"),
    )
