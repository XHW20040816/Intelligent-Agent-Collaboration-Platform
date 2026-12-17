from sqlalchemy import JSON, Boolean, Column, String, Text

from app.models.base import Base, TimestampMixin


class SkillConfig(Base, TimestampMixin):
    __tablename__ = "skill_configs"
    name = Column(String, unique=True, nullable=False, index=True)
    display_name = Column(String, nullable=False)
    description = Column(String, default="")
    enabled = Column(Boolean, default=True)
    content = Column(Text, default="")
    config = Column(JSON, default=dict)
