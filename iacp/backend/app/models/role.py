from sqlalchemy import JSON, Column, String

from app.models.base import Base, TimestampMixin


class Role(Base, TimestampMixin):
    __tablename__ = "roles"
    name = Column(String(40), unique=True, nullable=False)
    label = Column(String(80), default="")
    permissions = Column(JSON, nullable=False, default=list)
