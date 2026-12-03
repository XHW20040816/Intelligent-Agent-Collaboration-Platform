from sqlalchemy import Column, String, Float, Integer, Index
from app.models.base import Base, TimestampMixin


class DeviceTrust(Base, TimestampMixin):
    """设备信誉档案：按设备指纹哈希聚合成功/失败登录历史。

    device_hash 是 X-Device-Id（或 UA+IP 派生指纹）的 sha256，落库前已脱敏；
    trust_score 由服务在每次登录成功/失败后增减，用于分级挑战决策。
    """
    __tablename__ = "device_trust"
    device_hash = Column(String(64), nullable=False, unique=True, index=True)
    trust_score = Column(Float, nullable=False, default=100.0)
    success_count = Column(Integer, nullable=False, default=0)
    failure_count = Column(Integer, nullable=False, default=0)
    last_ip = Column(String(64), nullable=False, default="")
    last_seen_at = Column(String(32), nullable=False, default="")
