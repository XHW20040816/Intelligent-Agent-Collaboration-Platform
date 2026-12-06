"""JWT 工具模块 — 生成、验证、刷新 access/refresh token。

签名走 ``app.core.jwt_keys`` 的密钥环：token header 带 kid，校验时遍历
整个环，因此支持密钥轮换与新旧密钥平滑过渡。
"""
import uuid
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.core import jwt_keys


def create_access_token(
    user_id: str, role: str, username: str | None, token_version: int = 0
) -> str:
    """生成 access_token (15分钟有效期)。

    token_version 写入 tv 声明：改密/重置密码后用户级自增，中间件比对
    数据库值即可让旧 access token 立刻失效（无需等 15 分钟过期）。
    """
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "role": role,
        "username": username or "",
        "tv": int(token_version or 0),
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
        "iat": now,
        "jti": uuid.uuid4().hex,
        "type": "access",
    }
    return jwt_keys.encode(payload)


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
    return jwt_keys.encode(payload)


def decode_token(token: str) -> dict:
    """解码 JWT，返回 payload。

    Raises:
        jwt.ExpiredSignatureError
        jwt.InvalidTokenError
    """
    return jwt_keys.decode(token)


def get_token_expires_at(token: str) -> datetime:
    """从 refresh_token 解析过期时间，用于写入 refresh_tokens 表。"""
    payload = jwt_keys.decode(token, verify_exp=False)
    return datetime.fromtimestamp(payload["exp"], tz=timezone.utc).replace(tzinfo=None)
