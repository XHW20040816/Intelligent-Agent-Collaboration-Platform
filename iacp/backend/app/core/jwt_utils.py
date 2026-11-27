"""JWT 工具模块 — 生成、验证、刷新 access/refresh token。"""
from datetime import datetime, timedelta, timezone
import uuid
import jwt
from app.config import settings


def create_access_token(user_id: str, role: str, username: str | None) -> str:
    """生成 access_token (15分钟有效期)。"""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "role": role,
        "username": username or "",
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
        "iat": now,
        "jti": uuid.uuid4().hex,
        "type": "access",
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_refresh_token(user_id: str) -> str:
    """生成 refresh_token (7天有效期)。"""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "exp": now + timedelta(days=settings.refresh_token_expire_days),
        "iat": now,
        "jti": uuid.uuid4().hex,
        "type": "refresh",
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict:
    """解码 JWT，返回 payload。

    Raises:
        jwt.ExpiredSignatureError
        jwt.InvalidTokenError
    """
    return jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])


def get_token_expires_at(token: str) -> datetime:
    """从 refresh_token 解析过期时间，用于写入 refresh_tokens 表。"""
    payload = jwt.decode(
        token, settings.jwt_secret_key,
        algorithms=[settings.jwt_algorithm],
        options={"verify_exp": False},
    )
    return datetime.fromtimestamp(payload["exp"], tz=timezone.utc).replace(tzinfo=None)
