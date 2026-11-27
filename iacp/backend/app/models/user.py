from sqlalchemy import Column, String
from app.models.base import Base, TimestampMixin


class User(Base, TimestampMixin):
    __tablename__ = "users"
    username = Column(String(50), unique=True, nullable=True)
    password_hash = Column(String(255), nullable=True)
    nickname = Column(String(100), default="")
    email = Column(String(200), default="")
    role = Column(String(20), nullable=False, default="user")
    status = Column(String(20), nullable=False, default="active")
