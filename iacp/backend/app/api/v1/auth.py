import hashlib

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_user
from app.core.auth_cookies import REFRESH_COOKIE, clear_auth_cookies, set_auth_cookies
from app.core.captcha import create_captcha
from app.schemas.auth import (
    LoginRequest,
    PasswordChange,
    RecoveryLoginRequest,
    RefreshRequest,
    RegisterRequest,
)
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _client_ip(request: Request) -> str:
    """取真实客户端 IP，作为注册/登录风控的桶维度。

    部署在 nginx 等反向代理后面时 request.client.host 永远是代理地址，
    直接用它会把所有用户挤进同一个限流桶——一个人触发注册限流，
    全站都注册不了。优先取代理注入的 X-Real-IP / X-Forwarded-For
    （取最后一个跳，即最靠近服务端的一跳，避免伪造最左侧头绕过限流）。
    """
    real = (request.headers.get("x-real-ip") or "").strip()
    if real:
        return real
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops:
            return hops[-1]
    return request.client.host if request.client else "unknown"


def _device_id(request: Request) -> str:
    """设备指纹：优先前端持久化的 X-Device-Id，否则用 UA + IP 的短哈希。

    哈希只用于限流桶，不落库、不作为身份凭据。
    """
    raw = (request.headers.get("x-device-id") or "").strip()
    if raw:
        return raw[:64]
    ua = (request.headers.get("user-agent") or "").strip()
    if not ua:
        return ""
    seed = f"{ua}|{_client_ip(request)}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


@router.get("/captcha")
async def get_captcha():
    """获取一次性算术验证码（登录失败达阈值后需要）。"""
    return await create_captcha()


def _set_cookies(response: Response, result: dict) -> None:
    """token 同时以响应体（Bearer 兼容）与 HttpOnly Cookie（浏览器主通道）下发。"""
    set_auth_cookies(response, result.get("access_token", ""), result.get("refresh_token"))


@router.post("/register", status_code=201)
async def register(
    data: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """公开注册；系统首个用户成为管理员（可要求引导令牌）。"""
    result = await auth_service.register(
        db,
        data.username,
        data.password,
        data.nickname,
        email=data.email,
        bootstrap_token=request.headers.get("X-Bootstrap-Token"),
        client_id=_client_ip(request),
    )
    _set_cookies(response, result)
    return result


@router.post("/login")
async def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """登录，返回 access_token + refresh_token；高风险时要求验证码或 MFA。

    成功后同时以 HttpOnly Cookie 下发 token，浏览器后续请求免带 Authorization。
    """
    result = await auth_service.login(
        db,
        data.username,
        data.password,
        client_id=_client_ip(request),
        device_id=_device_id(request),
        captcha_id=data.captcha_id,
        captcha_answer=data.captcha_answer,
        mfa_code=data.mfa_code,
        recovery_code=data.recovery_code,
    )
    _set_cookies(response, result)
    return result


@router.post("/recovery-codes")
async def generate_recovery_codes(
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """生成（或再生成）TOTP 恢复码：明文仅本次响应返回一次。

    再生成会使全部未用旧码作废。验证器丢失时用恢复码登录：
    POST /auth/totp/recovery。
    """
    from app.services import recovery_code

    codes = await recovery_code.generate(db, user["id"])
    return {"codes": codes, "count": len(codes)}


@router.get("/recovery-codes/status")
async def recovery_codes_status(
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """当前账户剩余可用恢复码数量（不返回明文）。"""
    from app.services import recovery_code

    return await recovery_code.list_status(db, user["id"])


@router.post("/totp/recovery")
async def totp_recovery_login(
    data: RecoveryLoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """验证器丢失时的备用登录：用户名 + 密码 + 一次性恢复码。

    共享普通登录的全部风控（IP 封禁/限流/分级挑战），恢复码消费后作废。
    """
    result = await auth_service.recover_login(
        db,
        data.username,
        data.password,
        data.recovery_code,
        client_id=_client_ip(request),
        device_id=_device_id(request),
    )
    _set_cookies(response, result)
    return result


@router.get("/mfa/status")
async def mfa_status(
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """当前账户是否已启用 TOTP 两步验证。"""
    return await auth_service.mfa_status(db, user["id"])


@router.post("/mfa/setup")
async def mfa_setup(
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """生成 TOTP 密钥与 otpauth URI（验证 enable 后才真正生效）。"""
    return await auth_service.mfa_setup(db, user["id"])


@router.post("/mfa/enable")
async def mfa_enable(
    code: str = Body(..., embed=True),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """用一次动态码确认启用。"""
    return await auth_service.mfa_enable(db, user["id"], code)


@router.post("/mfa/disable")
async def mfa_disable(
    code: str = Body(..., embed=True),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """用当前动态码关闭两步验证。"""
    return await auth_service.mfa_disable(db, user["id"], code)


@router.post("/change-password")
async def change_password(
    data: PasswordChange,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """修改本人密码；成功后撤销全部 refresh token，需重新登录。"""
    return await auth_service.change_password(
        db, user["id"], data.current_password, data.new_password
    )


@router.post("/refresh")
async def refresh_token(
    request: Request,
    response: Response,
    data: RefreshRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """刷新 access_token：优先请求体，缺省时回退 HttpOnly Cookie。

    轮换出的新 token 对写回 Cookie，浏览器端无需自行保管 refresh token。
    """
    body_token = (data.refresh_token if data else "").strip()
    token = body_token or (request.cookies.get(REFRESH_COOKIE) or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="缺少 refresh_token")
    result = await auth_service.refresh(db, token)
    _set_cookies(response, result)
    return result


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    data: RefreshRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    """注销，撤销 refresh_token 并清除认证 Cookie。"""
    body_token = (data.refresh_token if data else "").strip()
    token = body_token or (request.cookies.get(REFRESH_COOKIE) or "").strip()
    if token:
        await auth_service.logout(db, token)
    clear_auth_cookies(response)
    return {"detail": "已注销"}
