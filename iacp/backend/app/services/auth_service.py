"""认证服务 — 注册、登录、刷新、注销。"""
from datetime import datetime, timezone
import hashlib
import secrets
import time
import bcrypt
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException

from app.config import settings
from app.models.user import User
from app.models.refresh_token import RefreshToken
from app.models.config import SystemConfig
from app.core.jwt_utils import (
    create_access_token, create_refresh_token,
    decode_token, get_token_expires_at,
)
from app.schemas.auth import UserOut


# ─── 登录失败限流（进程内，单实例足够） ─────────────────────────────
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_SECONDS = 300
_login_failures: dict[str, list[float]] = {}


def _recent_failures(username: str) -> list[float]:
    now = time.time()
    recent = [t for t in _login_failures.get(username, []) if now - t < LOGIN_LOCK_SECONDS]
    _login_failures[username] = recent
    return recent


def _check_login_rate_limit(username: str) -> None:
    if len(_recent_failures(username)) >= MAX_LOGIN_FAILURES:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")


def _record_login_failure(username: str) -> None:
    if len(_login_failures) > 10000:  # 防止随机用户名撑爆内存
        _login_failures.clear()
    _recent_failures(username).append(time.time())


# ─── 注册限流（按来源 IP，进程内） ─────────────────────────────────
MAX_REGISTER_PER_WINDOW = 10
REGISTER_WINDOW_SECONDS = 300
_register_hits: dict[str, list[float]] = {}


def _check_register_rate_limit(client_id: str) -> None:
    now = time.time()
    recent = [
        t for t in _register_hits.get(client_id, [])
        if now - t < REGISTER_WINDOW_SECONDS
    ]
    if len(_register_hits) > 10000:
        _register_hits.clear()
    _register_hits[client_id] = recent
    if len(recent) >= MAX_REGISTER_PER_WINDOW:
        raise HTTPException(status_code=429, detail="注册过于频繁，请稍后再试")
    recent.append(now)


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


def _hash_refresh_token(token: str) -> str:
    """refresh_token 只存哈希，避免明文落库。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_expired(expires_at: datetime) -> bool:
    """兼容 SQLite 的 naive datetime 与 Postgres 的 aware datetime。"""
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at < now


async def _issue_tokens(db: AsyncSession, user: User) -> dict:
    """签发 access/refresh token，refresh token 仅存哈希。"""
    access_token = create_access_token(user.id, user.role, user.username)
    refresh_token_str = create_refresh_token(user.id)
    db.add(RefreshToken(
        user_id=user.id,
        token=_hash_refresh_token(refresh_token_str),
        expires_at=get_token_expires_at(refresh_token_str),
    ))
    await db.commit()
    await db.refresh(user)
    return {
        "user": UserOut.model_validate(user),
        "access_token": access_token,
        "refresh_token": refresh_token_str,
        "token_type": "bearer",
    }


async def register(
    db: AsyncSession,
    username: str,
    password: str,
    nickname: str,
    bootstrap_token: str | None = None,
    client_id: str = "unknown",
) -> dict:
    """公开注册：系统首个用户成为管理员，后续注册用户为普通用户。

    首个管理员通过 system_config 占位行原子判定，避免并发出现两个管理员。
    配置 BOOTSTRAP_ADMIN_TOKEN 后，首个管理员注册必须携带匹配的引导令牌。
    """
    _check_register_rate_limit(client_id)

    existing = await db.execute(select(User).where(User.username == username))
    if existing.scalars().first():
        raise HTTPException(status_code=400, detail="用户名已存在")

    admin_result = await db.execute(select(User).where(User.role == "admin"))
    admin_exists = admin_result.scalars().first() is not None

    role = "user"
    if not admin_exists:
        expected = (settings.bootstrap_admin_token or "").strip()
        if expected:
            provided = (bootstrap_token or "").strip()
            if not provided or not secrets.compare_digest(provided, expected):
                raise HTTPException(
                    status_code=403,
                    detail="首次注册需要管理员引导令牌（X-Bootstrap-Token）",
                )
        # 原子占位：并发的第二个注册会命中主键冲突，自动降级为普通用户
        db.add(SystemConfig(key="bootstrap_admin", value=username))
        try:
            await db.flush()
            role = "admin"
        except IntegrityError:
            await db.rollback()
            role = "user"

    user = User(
        username=username,
        password_hash=_hash_password(password),
        nickname=nickname or username,
        role=role,
        status="active",
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=400, detail="用户名已存在")
    return await _issue_tokens(db, user)


async def login(db: AsyncSession, username: str, password: str) -> dict:
    """用户登录，返回 JWT token 对。"""
    _check_login_rate_limit(username)

    result = await db.execute(select(User).where(User.username == username))
    user = result.scalars().first()

    if not user or not user.password_hash:
        _record_login_failure(username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not _verify_password(password, user.password_hash):
        _record_login_failure(username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.status == "disabled":
        raise HTTPException(status_code=403, detail="账户已被禁用")

    _login_failures.pop(username, None)
    return await _issue_tokens(db, user)


async def refresh(db: AsyncSession, refresh_token_str: str) -> dict:
    """刷新 access_token。"""
    try:
        payload = decode_token(refresh_token_str)
    except Exception:
        raise HTTPException(status_code=401, detail="无效的 refresh_token")

    if payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="无效的 token 类型")

    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token == _hash_refresh_token(refresh_token_str))
    )
    rt = result.scalars().first()

    if not rt or rt.revoked:
        raise HTTPException(status_code=401, detail="Token 已被撤销")

    if _is_expired(rt.expires_at):
        raise HTTPException(status_code=401, detail="Token 已过期")

    sub = payload["sub"]
    user_result = await db.execute(select(User).where(User.id == sub))
    user = user_result.scalars().first()
    if not user:
        raise HTTPException(status_code=401, detail="用户不存在")
    # 禁用账户不允许再续期，否则禁用只对当前 access token 有效
    if user.status == "disabled":
        raise HTTPException(status_code=403, detail="账户已被禁用")

    # 轮换：条件更新保证并发刷新时只有一个请求能成功
    rotated = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.id == rt.id, RefreshToken.revoked.is_(False))
        .values(revoked=True)
    )
    if rotated.rowcount != 1:
        raise HTTPException(status_code=401, detail="Token 已被撤销")
    return await _issue_tokens(db, user)


async def logout(db: AsyncSession, refresh_token_str: str) -> None:
    """撤销 refresh_token。"""
    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token == _hash_refresh_token(refresh_token_str))
    )
    rt = result.scalars().first()
    if rt:
        rt.revoked = True
        await db.commit()
