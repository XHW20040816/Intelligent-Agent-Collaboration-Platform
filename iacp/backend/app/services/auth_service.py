"""认证服务 — 注册、登录、刷新、注销。"""
import asyncio
import hashlib
import secrets
from datetime import datetime, timezone

import bcrypt
from fastapi import HTTPException
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.jwt_utils import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_token_expires_at,
)
from app.core.permissions import permissions_for_role
from app.core.redis_client import (
    RateLimitBackendUnavailable,
    rate_limit_count,
    rate_limit_incr,
    rate_limit_reset,
)
from app.models.config import SystemConfig
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.schemas.auth import UserOut

# ─── 登录失败限流（Redis 计数，多 worker 共享） ──────────────────────
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_SECONDS = 300


async def _failure_count(key: str, window: int) -> int:
    try:
        return await rate_limit_count(key, window)
    except RateLimitBackendUnavailable as _exc:
        # 多 worker 下无法可靠计数时拒绝，而不是让爆破流量绕过限流
        raise HTTPException(status_code=503, detail="认证服务暂不可用") from _exc


def _login_lock_key(username: str, client_id: str = "") -> str:
    """锁定 key 必须含来源 IP。

    只用 username 时，知道对方账号名就能从自己的 IP 连错 5 次把该账号锁死，
    这是可用的拒绝服务。改成 username+IP 后，单个来源只能锁住自己的尝试，
    IP/设备维度的风控继续负责跨账号撞库。
    """
    return f"login:{username}:{client_id or 'unknown'}"


async def _check_login_rate_limit(username: str, client_id: str = "") -> None:
    failures = await _failure_count(_login_lock_key(username, client_id), LOGIN_LOCK_SECONDS)
    if failures >= MAX_LOGIN_FAILURES:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")


async def _check_risk_limits(client_id: str, device_id: str) -> None:
    """IP / 设备维度风控：单用户名被锁定后，攻击者仍可换用户名撞库。"""
    window = settings.login_risk_window_seconds
    ip_failures = await _failure_count(f"login_ip:{client_id or 'unknown'}", window)
    if ip_failures >= settings.login_ip_max_failures:
        raise HTTPException(status_code=429, detail="当前 IP 登录失败过多，请稍后再试")
    if device_id:
        device_failures = await _failure_count(f"login_device:{device_id}", window)
        if device_failures >= settings.login_device_max_failures:
            raise HTTPException(status_code=429, detail="当前设备登录失败过多，请稍后再试")


async def _record_login_failure(username: str, client_id: str = "", device_id: str = "") -> None:
    # 失败尝试只落在 Redis 计数里，会随窗口过期；事后无法回答"哪些账号被撞过"。
    # 补一条结构化 warning 作为审计线索兜底：用 repr 转义，避免用户名里的换行
    # 伪造日志行；不记录口令/验证码/令牌。
    logger.warning(
        f"[Auth] 登录失败 user={username!r} ip={client_id or '-'} "
        f"device={device_id or '-'}"
    )
    try:
        await rate_limit_incr(_login_lock_key(username, client_id), LOGIN_LOCK_SECONDS)
        # 账号全局失败计数仅用于验证码挑战判定，不参与锁定，避免跨 IP 锁号。
        await rate_limit_incr(f"login_account:{username}", LOGIN_LOCK_SECONDS)
        await rate_limit_incr(
            f"login_ip:{client_id or 'unknown'}", settings.login_risk_window_seconds
        )
        if device_id:
            await rate_limit_incr(
                f"login_device:{device_id}", settings.login_risk_window_seconds
            )
    except RateLimitBackendUnavailable as _exc:
        raise HTTPException(status_code=503, detail="认证服务暂不可用") from _exc


async def _clear_login_failures(username: str, client_id: str = "") -> None:
    await rate_limit_reset(_login_lock_key(username, client_id))


# ─── 注册限流（按来源 IP，Redis 计数，多 worker 共享） ────────────────
MAX_REGISTER_PER_WINDOW = 10
REGISTER_WINDOW_SECONDS = 300


async def _check_register_rate_limit(client_id: str) -> None:
    key = f"register:{client_id}"
    try:
        hits = await rate_limit_count(key, REGISTER_WINDOW_SECONDS)
    except RateLimitBackendUnavailable as _exc:
        raise HTTPException(status_code=503, detail="认证服务暂不可用") from _exc
    if hits >= MAX_REGISTER_PER_WINDOW:
        raise HTTPException(status_code=429, detail="注册过于频繁，请稍后再试")
    try:
        await rate_limit_incr(key, REGISTER_WINDOW_SECONDS)
    except RateLimitBackendUnavailable as _exc:
        raise HTTPException(status_code=503, detail="认证服务暂不可用") from _exc


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


# 用户不存在时也做一次等价 bcrypt，抹平"存在与否"的响应时间差，
# 否则攻击者可据此批量枚举有效账号（时序侧信道）。
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"iacp-dummy-password", bcrypt.gensalt()).decode("ascii")


def _verify_password(password: str, hashed: str) -> bool:
    """校验口令；超长输入直接判错，绝不让 bcrypt 的 ValueError 冒成 500。

    入口 schema 已做 UTF-8 字节校验，这里保留第二道防线：内部调用、旧客户端
    绕过 schema、或历史脏数据都不应让公开登录接口返回 500。
    """
    raw = password.encode("utf-8")
    if len(raw) > 72:
        return False
    try:
        return bcrypt.checkpw(raw, hashed.encode("utf-8"))
    except ValueError:
        return False


def _hash_refresh_token(token: str) -> str:
    """refresh_token 只存哈希，避免明文落库。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_expired(expires_at: datetime) -> bool:
    """兼容 SQLite 的 naive datetime 与 Postgres 的 aware datetime。"""
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at < now


def _seconds_since(value: datetime | None) -> float | None:
    """距 value 的秒数；None 表示无法判定。兼容 naive/aware。"""
    if value is None:
        return None
    now = datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (now - value).total_seconds()


async def _issue_tokens(db: AsyncSession, user: User) -> dict:
    """签发 access/refresh token，refresh token 仅存哈希。"""
    access_token = create_access_token(
        user.id, user.role, user.username, getattr(user, "token_version", 0) or 0
    )
    refresh_token_str = create_refresh_token(user.id)
    db.add(RefreshToken(
        user_id=user.id,
        token=_hash_refresh_token(refresh_token_str),
        expires_at=get_token_expires_at(refresh_token_str),
    ))
    await db.commit()
    await db.refresh(user)
    user_out = UserOut.model_validate(user).model_copy(
        update={"permissions": permissions_for_role(user.role)}
    )
    return {
        "user": user_out,
        "access_token": access_token,
        "refresh_token": refresh_token_str,
        "token_type": "bearer",
    }


def _ensure_registration_allowed(email: str, invite_token: str | None = None) -> None:
    """普通注册的闸门：公开注册开关 / 邀请码 + 邮箱域白名单。

    首次管理员引导（无活跃管理员）不走这里，仍由 BOOTSTRAP_ADMIN_TOKEN
    把关；否则生产部署将无法完成初始化。
    """
    if not settings.allow_registration:
        expected = (settings.registration_invite_code or "").strip()
        if not expected:
            raise HTTPException(
                status_code=403,
                detail="注册已关闭，请联系管理员开通账号",
            )
        provided = (invite_token or "").strip()
        if (
            not provided
            or not secrets.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            )
        ):
            raise HTTPException(
                status_code=403,
                detail="注册邀请码不正确（请向管理员获取）",
            )
    domains = [
        item.strip().lower().lstrip("@")
        for item in (settings.registration_email_domains or "").split(",")
        if item.strip()
    ]
    if not domains:
        return
    email_norm = (email or "").strip().lower()
    domain = email_norm.rsplit("@", 1)[-1] if "@" in email_norm else ""
    if domain not in domains:
        raise HTTPException(
            status_code=403,
            detail="注册邮箱不在允许的域名内",
        )


async def register(
    db: AsyncSession,
    username: str,
    password: str,
    nickname: str,
    email: str = "",
    bootstrap_token: str | None = None,
    client_id: str = "unknown",
) -> dict:
    """公开注册：系统首个用户成为管理员，后续注册用户为普通用户。

    首个管理员通过 system_config 占位行原子判定，避免并发出现两个管理员。
    配置 BOOTSTRAP_ADMIN_TOKEN 后，首个管理员注册必须携带匹配的引导令牌。
    """
    await _check_register_rate_limit(client_id)

    if email:
        from app.services.email_notifier import is_valid_email

        if not is_valid_email(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")

    existing = await db.execute(select(User).where(User.username == username))
    if existing.scalars().first():
        raise HTTPException(status_code=400, detail="用户名已存在")

    # 只有"活跃管理员"才算管理员存在：占位行可能指向已被删除的用户
    # （此时若把占位行当作已引导，系统将永远没有管理员，谁也注册不进来）。
    admin_result = await db.execute(
        select(User).where(User.role == "admin", User.status == "active")
    )
    admin_exists = admin_result.scalars().first() is not None

    # 已有活跃管理员 → 这是普通注册，受注册开关与邮箱域白名单约束；
    # 无活跃管理员 → 首次引导路径，交给下面的 BOOTSTRAP_ADMIN_TOKEN 判定。
    if admin_exists:
        _ensure_registration_allowed(email, bootstrap_token)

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
        # 原子占位：并发的第二个注册会命中主键冲突，走接管/降级判定
        db.add(SystemConfig(key="bootstrap_admin", value=username))
        try:
            await db.flush()
            role = "admin"
        except IntegrityError:
            await db.rollback()
            # 占位行已存在。指向的用户还是活跃管理员 → 正常并发，降级为普通
            # 用户；指向的用户已不存在（管理员被删除）→ 原子接管占位行。
            # 接管用条件 UPDATE（WHERE value=旧值）保证并发下只有一个赢家。
            old = await db.execute(
                select(SystemConfig.value).where(
                    SystemConfig.key == "bootstrap_admin"
                )
            )
            old_value = old.scalar_one_or_none()
            takeover = False
            if old_value:
                owner = await db.execute(
                    select(User).where(
                        User.username == old_value,
                        User.role == "admin",
                        User.status == "active",
                    )
                )
                takeover = owner.scalars().first() is None
            if takeover:
                claimed = await db.execute(
                    update(SystemConfig)
                    .where(
                        SystemConfig.key == "bootstrap_admin",
                        SystemConfig.value == old_value,
                    )
                    .values(value=username)
                )
                if claimed.rowcount == 1:
                    role = "admin"
                    logger.warning(
                        f"[Register] bootstrap_admin 占位行指向的用户 {old_value!r} "
                        f"已不存在，由新注册用户 {username!r} 接管管理员"
                    )
            if role != "admin":
                role = "user"

    user = User(
        username=username,
        # bcrypt 是纯 CPU 密集操作（单次 ~250ms），直接在事件循环里执行会
        # 阻塞整个 worker 处理所有并发请求，必须放到线程池。
        password_hash=await asyncio.to_thread(_hash_password, password),
        nickname=nickname or username,
        email=(email or "").strip(),
        role=role,
        status="active",
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as _exc:  # pragma: no cover - 并发注册同名用户
        await db.rollback()  # pragma: no cover
        raise HTTPException(status_code=400, detail="用户名已存在") from _exc  # pragma: no cover
    # 新用户默认拥有 4 个私有智能体（模型/密钥留空，由本人配置）
    from app.core.default_agents import seed_default_agents

    await seed_default_agents(db, user.id)
    return await _issue_tokens(db, user)


async def _consume_totp_code(user_id: str, code: str) -> None:
    """登录用 TOTP 一次性消费：同一用户同一动态码 120 秒内只能用一次。"""
    import hashlib

    from app.core.redis_client import get_redis

    key = f"totp:used:{user_id}:{hashlib.sha256(code.encode()).hexdigest()}"
    try:
        redis = await get_redis()
        ok = await redis.set(key, "1", nx=True, ex=120)
    except Exception as exc:
        logger.error(f"[Auth] TOTP 防重放存储不可用: {exc}")
        raise HTTPException(status_code=503, detail="认证服务暂不可用，请稍后重试") from exc
    if not ok:
        raise HTTPException(
            status_code=401,
            detail={"code": "mfa_reused", "message": "动态验证码已使用，请等待下一次刷新"},
        )


async def login(
    db: AsyncSession,
    username: str,
    password: str,
    client_id: str = "",
    device_id: str = "",
    captcha_id: str = "",
    captcha_answer: str = "",
    mfa_code: str = "",
    recovery_code: str = "",
) -> dict:
    """用户登录，返回 JWT token 对。

    风控顺序：IP 封禁 → 用户名锁定 → IP/设备失败限流 → 分级挑战（验证码
    或强制 MFA）→ 密码校验 → TOTP/恢复码。所有失败都会同时累加用户名、
    IP、设备三个计数，并降低设备信誉分；信誉分进入分级挑战决策。
    """
    from app.core import ip_ban
    from app.services import device_risk
    from app.services import recovery_code as recovery_service

    if await ip_ban.is_banned(client_id):
        raise HTTPException(status_code=403, detail="当前来源已被临时封禁")

    await _check_login_rate_limit(username, client_id)
    await _check_risk_limits(client_id, device_id)

    result = (
        await db.execute(select(User).where(User.username == username))
        if db is not None
        else None
    )
    user = result.scalars().first() if result is not None else None

    risk = await device_risk.assess(db, client_id=client_id, device_id=device_id)
    challenge = device_risk.decide_challenge(risk, bool(user and user.mfa_enabled))
    if challenge == "deny":
        await _record_login_failure(username, client_id, device_id)
        await device_risk.record_failure(db, device_id, client_id)
        raise HTTPException(status_code=403, detail="登录环境风险过高，请稍后重试")

    failures = await _failure_count(f"login_account:{username}", LOGIN_LOCK_SECONDS)
    if challenge == "captcha" or failures >= settings.login_captcha_after:
        from app.core.captcha import verify_captcha

        if not captcha_id or not captcha_answer:
            raise HTTPException(
                status_code=400,
                detail={"code": "captcha_required", "message": "请输入验证码后重试"},
            )
        if not await verify_captcha(captcha_id, captcha_answer):
            await _record_login_failure(username, client_id, device_id)
            await device_risk.record_failure(db, device_id, client_id)
            raise HTTPException(
                status_code=400,
                detail={"code": "captcha_invalid", "message": "验证码错误或已过期"},
            )

    if not user or not user.password_hash:
        # 恒定时间：与真实账号走同样的一轮 bcrypt，避免账号枚举。
        await asyncio.to_thread(_verify_password, password, _DUMMY_PASSWORD_HASH)
        await _record_login_failure(username, client_id, device_id)
        await device_risk.record_failure(db, device_id, client_id)
        await ip_ban.record_failure(client_id)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    # 同样放到线程池：登录是最容易被并发打满的接口
    if not await asyncio.to_thread(_verify_password, password, user.password_hash):
        await _record_login_failure(username, client_id, device_id)
        await device_risk.record_failure(db, device_id, client_id)
        await ip_ban.record_failure(client_id)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.status == "disabled":
        raise HTTPException(status_code=403, detail="账户已被禁用")

    if user.mfa_enabled:
        if not mfa_code and not recovery_code:
            raise HTTPException(
                status_code=401,
                detail={"code": "mfa_required", "message": "请输入动态验证码或恢复码"},
            )
        verified = False
        if mfa_code:
            # 主验证器优先；不匹配时再试备用验证器（第二台设备）。
            if await _verify_totp_any(user, mfa_code):
                await _consume_totp_code(user.id, mfa_code)
                verified = True
        if not verified and recovery_code:
            await recovery_service.recover_login(db, user.id, recovery_code)
            verified = True
        if not verified and mfa_code:
            # 6 位纯数字是 TOTP 的定长格式，不可能是恢复码（8 位十六进制）。
            # 无条件再走一次恢复码校验会白跑一次 HMAC/查询，还会让
            # "手抖输错动态码"看起来像在试恢复码。只有格式不像 TOTP 时才兜底。
            code_text = mfa_code.strip()
            if not (len(code_text) == 6 and code_text.isdigit()):
                try:
                    await recovery_service.recover_login(db, user.id, mfa_code)
                    verified = True
                except HTTPException:
                    pass
        if not verified:
            await _record_login_failure(username, client_id, device_id)
            await device_risk.record_failure(db, device_id, client_id)
            await ip_ban.record_failure(client_id)
            raise HTTPException(
                status_code=401,
                detail={"code": "mfa_invalid", "message": "动态验证码错误"},
            )

    await _clear_login_failures(username, client_id)
    await device_risk.record_success(db, device_id, client_id)
    return await _issue_tokens(db, user)


async def recover_login(
    db: AsyncSession,
    username: str,
    password: str,
    recovery_code: str,
    client_id: str = "",
    device_id: str = "",
) -> dict:
    """验证器丢失时的备用登录：用户名 + 密码 + 一次性恢复码。

    与普通登录共享全部风控（封禁/限流/分级挑战），恢复码单次消费后作废。
    """
    from app.core import ip_ban
    from app.services import device_risk
    from app.services import recovery_code as recovery_service

    if await ip_ban.is_banned(client_id):
        raise HTTPException(status_code=403, detail="当前来源已被临时封禁")
    await _check_login_rate_limit(username, client_id)
    await _check_risk_limits(client_id, device_id)

    result = (
        await db.execute(select(User).where(User.username == username))
        if db is not None
        else None
    )
    user = result.scalars().first() if result is not None else None
    # 恒定时间：无论账号是否存在都跑一轮 bcrypt，杜绝恢复码入口的账号枚举。
    hashed = user.password_hash if (user and user.password_hash) else _DUMMY_PASSWORD_HASH
    password_ok = await asyncio.to_thread(_verify_password, password, hashed)
    if not user or not user.password_hash or not password_ok or user.status == "disabled":
        await _record_login_failure(username, client_id, device_id)
        await device_risk.record_failure(db, device_id, client_id)
        await ip_ban.record_failure(client_id)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    risk = await device_risk.assess(db, client_id=client_id, device_id=device_id)
    if risk["level"] == "deny":
        await _record_login_failure(username, client_id, device_id)
        raise HTTPException(status_code=403, detail="登录环境风险过高，请稍后重试")

    await recovery_service.recover_login(db, user.id, recovery_code)
    await _clear_login_failures(username, client_id)
    await device_risk.record_success(db, device_id, client_id)
    return await _issue_tokens(db, user)


async def refresh(db: AsyncSession, refresh_token_str: str) -> dict:
    """刷新 access_token，并检测 refresh 令牌重放。

    正常轮换会把旧 token 标记为 revoked 并写 rotated_at。之后任何再次使用
    这个旧 token 的请求都视为重放（可能是攻击者拿到了旧值），撤销该用户
    全部活跃 refresh token，强制所有会话重新登录。不做"宽限窗口内仍可换
    access"的兼容：那会让被窃取的旧 token 在窗口内继续续命，而双标签页
    的体验问题应由前端串行刷新解决，不应牺牲令牌轮换的安全语义。
    """
    try:
        payload = decode_token(refresh_token_str)
    except Exception as _exc:
        raise HTTPException(status_code=401, detail="无效的 refresh_token") from _exc

    if payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="无效的 token 类型")

    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token == _hash_refresh_token(refresh_token_str))
    )
    rt = result.scalars().first()
    if not rt:
        raise HTTPException(status_code=401, detail="Token 已被撤销")

    sub = payload["sub"]
    user_result = await db.execute(select(User).where(User.id == sub))
    user = user_result.scalars().first()
    if not user:
        raise HTTPException(status_code=401, detail="用户不存在")
    # 禁用账户不允许再续期，否则禁用只对当前 access token 有效
    if user.status == "disabled":
        raise HTTPException(status_code=403, detail="账户已被禁用")

    if rt.revoked:
        if rt.rotated_at is not None:
            # 正常轮换后的旧 token 被再次使用 = 重放。撤销该用户全部活跃
            # refresh token，让被窃取的旧链无法继续续期；代价是所有会话
            # 需要重新登录，这是检测到凭证泄露时的预期行为。
            await db.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.user_id == user.id,
                    RefreshToken.revoked.is_(False),
                )
                .values(revoked=True, rotated_at=None)
            )
            await db.commit()
            logger.warning(
                f"[Auth] 检测到 refresh token 重放，已撤销 user={user.id} 的全部会话"
            )
        raise HTTPException(status_code=401, detail="Token 已被撤销")
    if _is_expired(rt.expires_at):
        raise HTTPException(status_code=401, detail="Token 已过期")

    # 轮换：条件更新保证并发刷新时只有一个请求能成功
    rotated = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.id == rt.id, RefreshToken.revoked.is_(False))
        .values(
            revoked=True,
            rotated_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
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
        # 主动注销不留宽限：旧 token 不能再换 access_token
        rt.rotated_at = None
        await db.commit()


async def change_password(
    db: AsyncSession, user_id: str, current_password: str, new_password: str
) -> dict:
    """修改本人密码，并撤销该账号全部 refresh token。"""
    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not await asyncio.to_thread(_verify_password, current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="当前密码错误")
    if current_password == new_password:
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同")
    user.password_hash = await asyncio.to_thread(_hash_password, new_password)
    # 自增会话版本：改密前签发出去的 access token 立即作废，不必再等
    # 15 分钟过期（与"禁用账号立即生效"保持同一语义）。
    user.token_version = (user.token_version or 0) + 1
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked.is_(False))
        .values(revoked=True, rotated_at=None)
    )
    await db.commit()
    return {"detail": "密码已修改，请重新登录"}


async def reset_password(db: AsyncSession, user_id: str) -> dict:
    """管理员重置密码：生成一次性临时密码，并撤销全部 refresh token。"""
    import secrets

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    temporary = "Tmp" + secrets.token_hex(6)
    user.password_hash = await asyncio.to_thread(_hash_password, temporary)
    # 同 change_password：重置后旧 access token 立即失效
    user.token_version = (user.token_version or 0) + 1
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked.is_(False))
        .values(revoked=True, rotated_at=None)
    )
    await db.commit()
    return {"temporary_password": temporary, "detail": "临时密码只显示一次，请立即交付用户"}

async def _verify_totp_any(user: User, code: str) -> bool:
    """主验证器优先，其次备用验证器；任一匹配即通过。

    两份密钥独立存储（都加密落库）：手机丢失但备用设备在手时不必消耗
    一次性恢复码，恢复码只作为"两个验证器都不可用"时的最后出口。
    """
    if not code:
        return False
    from app.core.totp import verify_code
    from app.schemas.agent import decrypt_api_key

    for stored in (user.mfa_secret, user.mfa_backup_secret):
        if not stored:
            continue
        try:
            secret = decrypt_api_key(stored)
        except Exception as exc:  # 密钥解密失败不应把登录打成 500
            logger.warning(f"[Auth] MFA 密钥解密失败: {exc}")
            continue
        if verify_code(secret, code):
            return True
    return False


async def mfa_status(db: AsyncSession, user_id: str) -> dict:
    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    from sqlalchemy import func

    from app.models.recovery_code import RecoveryCode

    remaining = (
        await db.execute(
            select(func.count())
            .select_from(RecoveryCode)
            .where(RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None))
        )
    ).scalar_one()
    return {
        "enabled": bool(user.mfa_enabled),
        "backup_enabled": bool(user.mfa_enabled and user.mfa_backup_secret),
        "recovery_codes_remaining": int(remaining or 0),
        # 余量低于 2 个时前端提示自助再生成，避免"最后一个恢复码用掉才发现"
        "recovery_codes_low": bool(user.mfa_enabled and int(remaining or 0) <= 2),
    }


async def mfa_setup(db: AsyncSession, user_id: str) -> dict:
    """生成 TOTP 密钥（尚未启用，需调用 enable 验证一次动态码）。"""
    from app.core.totp import generate_secret, provisioning_uri
    from app.schemas.agent import encrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user.mfa_enabled:
        raise HTTPException(status_code=409, detail="两步验证已启用，请先关闭")
    secret = generate_secret()
    user.mfa_secret = encrypt_api_key(secret)[0]
    user.mfa_enabled = False
    await db.commit()
    return {
        "secret": secret,
        "otpauth_uri": provisioning_uri(secret, user.username or user.id),
        "digits": 6,
        "period": 30,
    }


async def mfa_enable(db: AsyncSession, user_id: str, code: str) -> dict:
    from app.core.totp import verify_code
    from app.schemas.agent import decrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user or not user.mfa_secret:
        raise HTTPException(status_code=400, detail="请先生成两步验证密钥")
    secret = decrypt_api_key(user.mfa_secret)
    if not verify_code(secret, code):
        raise HTTPException(status_code=400, detail="动态验证码错误")
    user.mfa_enabled = True
    await db.commit()
    return {"enabled": True}


async def mfa_disable(db: AsyncSession, user_id: str, code: str) -> dict:
    from app.core.totp import verify_code
    from app.schemas.agent import decrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user or not user.mfa_enabled or not user.mfa_secret:
        raise HTTPException(status_code=400, detail="两步验证未启用")
    secret = decrypt_api_key(user.mfa_secret)
    if not verify_code(secret, code):
        raise HTTPException(status_code=400, detail="动态验证码错误")
    user.mfa_enabled = False
    user.mfa_secret = None
    user.mfa_backup_secret = None
    await db.commit()
    return {"enabled": False}


async def mfa_backup_setup(db: AsyncSession, user_id: str) -> dict:
    """生成备用验证器密钥：需主验证器已启用，且要用一次动态码确认才生效。"""
    from app.core.totp import generate_secret, provisioning_uri
    from app.schemas.agent import encrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not user.mfa_enabled or not user.mfa_secret:
        raise HTTPException(status_code=400, detail="请先启用两步验证，再绑定备用验证器")
    secret = generate_secret()
    user.mfa_backup_secret = encrypt_api_key(secret)[0]
    await db.commit()
    return {
        "secret": secret,
        # label 里带 "Backup"，避免两台设备的条目在验证器 App 里同名分不清
        "otpauth_uri": provisioning_uri(secret, f"{user.username or user.id}-Backup"),
        "digits": 6,
        "period": 30,
    }


async def mfa_backup_enable(db: AsyncSession, user_id: str, code: str) -> dict:
    """用备用验证器的一次动态码确认绑定（此时主验证器仍可用）。"""
    from app.core.totp import verify_code
    from app.schemas.agent import decrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user or not user.mfa_enabled:
        raise HTTPException(status_code=400, detail="两步验证未启用")
    if not user.mfa_backup_secret:
        raise HTTPException(status_code=400, detail="请先生成备用验证器密钥")
    secret = decrypt_api_key(user.mfa_backup_secret)
    if not verify_code(secret, code):
        raise HTTPException(status_code=400, detail="备用验证器动态码错误")
    await db.commit()
    return {"backup_enabled": True}


async def mfa_backup_disable(db: AsyncSession, user_id: str, code: str) -> dict:
    """解绑备用验证器；要求主验证器的动态码，防止"只拿到备用设备就能摘掉主因子"。"""
    from app.core.totp import verify_code
    from app.schemas.agent import decrypt_api_key

    user = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if not user or not user.mfa_enabled or not user.mfa_secret:
        raise HTTPException(status_code=400, detail="两步验证未启用")
    secret = decrypt_api_key(user.mfa_secret)
    if not verify_code(secret, code):
        raise HTTPException(status_code=400, detail="主验证器动态码错误")
    user.mfa_backup_secret = None
    await db.commit()
    return {"backup_enabled": False}
