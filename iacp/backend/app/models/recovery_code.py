from sqlalchemy import Column, DateTime, Index, String

from app.models.base import Base, TimestampMixin


class RecoveryCode(Base, TimestampMixin):
    """TOTP 恢复码：验证器丢失时的备用登录因子。

    只存 sha256 哈希，明文仅在生成响应里出现一次；used_at 非空表示已消费，
    生成新批次时旧码整批作废（由服务层按 user_id 删除未用行实现）。
    """
    __tablename__ = "totp_recovery_codes"
    user_id = Column(String, nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    used_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_recovery_user_used", "user_id", "used_at"),
    )
