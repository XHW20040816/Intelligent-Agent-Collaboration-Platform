from sqlalchemy import Column, String

from app.models.base import Base


class SystemConfig(Base):
    __tablename__ = "system_config"
    key = Column(String, primary_key=True)
    value = Column(String, nullable=False)
