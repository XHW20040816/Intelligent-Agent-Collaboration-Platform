"""同源请求校验（CSRF 第二道防线）。

浏览器认证主通道是 HttpOnly Cookie，跨站请求会自动携带，SameSite=Lax
只是主要兜底（老浏览器兼容差异、部分子站场景仍有缝隙）。本中间件对
带来源的写请求做白名单校验：Origin/Referer 存在且不在白名单 → 403。

不带来源的请求（脚本/Agent/curl）不受影响——浏览器永远会带 Origin，
非浏览器客户端无法被 CSRF 利用。
"""
from urllib.parse import urlparse

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.config import is_production, settings

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# 回环地址的三种写法在浏览器里是三个「不同」的 origin，但对本机服务而言指向
# 同一处。开发者习惯 localhost、CI（Playwright baseURL）与容器探针习惯
# 127.0.0.1，不归一化就会把本机请求判成跨站并 403。
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _loopback_aliases(origin: str) -> set[str]:
    """回环来源补齐别名；非回环来源原样返回，不放宽任何外部域名。"""
    parsed = urlparse(origin)
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        return {origin}
    port = f":{parsed.port}" if parsed.port else ""
    return {f"http://{host}{port}" for host in ("localhost", "127.0.0.1")}


def allowed_origins(host_header: str = "") -> set[str]:
    """白名单：CORS_ORIGINS + FRONTEND_BASE_URL + 当前 Host 的两种 scheme。"""
    origins: set[str] = set()
    for item in settings.cors_origins.split(",") + [settings.frontend_base_url]:
        item = item.strip().rstrip("/")
        if item:
            origins.update(_loopback_aliases(item))
    # 生产环境不允许"信任请求 Host"：DNS rebinding 时攻击者可让浏览器把
    # evil.example 解析到本机，再以 http://evil.example 作为 Origin 通过校验。
    # 白名单只保留显式配置的 CORS_ORIGINS / FRONTEND_BASE_URL。
    host = (host_header or "").strip().lower()
    if host and not is_production():
        origins.add(f"http://{host}")
        origins.add(f"https://{host}")
    return origins


def request_origin(request: Request) -> str:
    """提取请求来源 origin：优先 Origin，回退 Referer 的 scheme://host[:port]。"""
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        return origin
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return ""


class OriginGuardMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in _UNSAFE_METHODS and request.url.path.startswith("/api/"):
            origin = request_origin(request)
            if origin:
                allowed = {o.lower() for o in allowed_origins(request.headers.get("host", ""))}
                if origin.lower() not in allowed:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "跨站来源请求已被拒绝"},
                    )
        return await call_next(request)
