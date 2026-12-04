"""JWT 的 HttpOnly Cookie 下发与清除。

前端主通道：登录/刷新成功后以 Set-Cookie 下发 access/refresh token，
浏览器对同源请求自动携带，脚本无法读取（缓解 XSS 窃取持久化 token）。
Bearer 头保留给脚本/Agent/测试；中间件优先 Bearer，其次 Cookie。
"""
from fastapi import Response

from app.config import settings

ACCESS_COOKIE = "iacp_access_token"
REFRESH_COOKIE = "iacp_refresh_token"


def _cookie_params() -> dict:
    return {
        "httponly": True,
        "secure": settings.cookie_secure,
        "samesite": settings.cookie_samesite,
        "domain": settings.cookie_domain or None,
        "path": "/",
    }


def set_auth_cookies(
    response: Response, access_token: str, refresh_token: str | None = None
) -> None:
    """登录/注册/刷新成功后下发认证 Cookie；refresh 轮换会同时覆盖两个值。"""
    response.set_cookie(
        ACCESS_COOKIE,
        access_token,
        max_age=settings.access_token_expire_minutes * 60,
        **_cookie_params(),
    )
    if refresh_token:
        response.set_cookie(
            REFRESH_COOKIE,
            refresh_token,
            max_age=settings.refresh_token_expire_days * 86400,
            **_cookie_params(),
        )


def clear_auth_cookies(response: Response) -> None:
    """注销时清除认证 Cookie；删除参数必须与写入时一致才能生效。"""
    for name in (ACCESS_COOKIE, REFRESH_COOKIE):
        response.delete_cookie(name, path="/", domain=settings.cookie_domain or None)
