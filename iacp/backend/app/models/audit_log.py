from sqlalchemy import Column, String, Integer, Text, DateTime, Index
from app.models.base import Base, TimestampMixin


class AuditLog(Base, TimestampMixin):
    """管理员/运维写操作的结构化留痕。

    与 messages（IoA 协议审计）分开：这里回答“谁在什么时候改了哪个对象”，
    记录 actor、动作、资源、结果码与来源 IP，支持按 actor/资源类型检索。
    prev_hash/hash 组成哈希链：任何一条历史记录被篡改都能被 verify 检出。
    """
    __tablename__ = "audit_logs"
    actor_id = Column(String(64), nullable=False, default="", index=True)
    actor_name = Column(String(100), nullable=False, default="")
    actor_role = Column(String(30), nullable=False, default="")
    action = Column(String(120), nullable=False, index=True)
    target_type = Column(String(60), nullable=False, default="", index=True)
    target_id = Column(String(64), nullable=False, default="")
    detail = Column(Text, nullable=False, default="")
    status_code = Column(Integer, nullable=False, default=200)
    ip = Column(String(64), nullable=False, default="")
    request_id = Column(String(64), nullable=False, default="")
    prev_hash = Column(String(64), nullable=False, default="")
    hash = Column(String(64), nullable=False, default="")

    __table_args__ = (
        Index("ix_audit_actor_created", "actor_id", "created_at"),
        Index("ix_audit_target", "target_type", "target_id"),
    )
