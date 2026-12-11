from sqlalchemy import Boolean, Column, Integer, String

from app.models.base import Base, TimestampMixin


class User(Base, TimestampMixin):
    __tablename__ = "users"
    username = Column(String(50), unique=True, nullable=True)
    password_hash = Column(String(255), nullable=True)
    nickname = Column(String(100), default="")
    email = Column(String(200), default="")
    role = Column(String(20), nullable=False, default="user")
    status = Column(String(20), nullable=False, default="active")
    mfa_secret = Column(String(255), nullable=True)
    mfa_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    # 会话版本号：签发 access token 时写进 tv 声明，改密/重置密码时自增，
    # 中间件比对不一致即 401。否则改密后旧 access token 仍能用满 15 分钟，
    # 与被禁用账号"立即失效"的行为不一致。
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    # 所属团队：知识条目 visibility=team 时按此判定可见范围。
    # 与 role 解耦——角色变更不应改变历史条目的共享范围。
    team_id = Column(String, nullable=True, index=True)
