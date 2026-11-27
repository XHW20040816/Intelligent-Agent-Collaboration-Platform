"""
API 认证中间件 — Bearer Token 鉴权（JWT + 旧 API_TOKEN 双模）。

权限矩阵:
    公开（免鉴权）:
        /health, /api/v1/health, /docs, /openapi.json, /favicon.ico
        /api/v1/auth/register, /api/v1/auth/login, /api/v1/auth/refresh
        /api/v1/ws
    匿名（仅 Agent 自注册/心跳，Agent 进程无用户凭据）:
        POST /api/v1/agents
        POST /api/v1/agents/{id}/heartbeat
    需认证（任意已登录用户）:
        其余全部 API，包括所有 GET 查询
    管理员专属（role=admin）:
        /api/v1/users/*, /api/v1/messages*
        /api/v1/skills*（写）
        /api/v1/agents*（写，注册/心跳除外）
        /api/v1/knowledge/clear
        /api/v1/config*（写）
"""
import jwt
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from fastapi import Request


PUBLIC_PATHS = {
    "/health", "/api/v1/health", "/docs", "/openapi.json", "/favicon.ico",
    "/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/refresh",
    # 注销仅凭 refresh_token 本身即可完成，access token 过期时也应可用
    "/api/v1/auth/logout",
    "/api/v1/ws",
}


def _is_agent_self_service(path: str, method: str) -> bool:
    """Agent 进程的注册与心跳：无用户凭据，保持匿名。"""
    if method != "POST":
        return False
    if path == "/api/v1/agents":
        return True
    if path.startswith("/api/v1/agents/") and path.endswith("/heartbeat"):
        return True
    return False


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        method = request.method

        # 1. 公开路径直接放行
        if path in PUBLIC_PATHS:
            return await call_next(request)

        # OPTIONS 预检免鉴权
        if method == "OPTIONS":
            return await call_next(request)

        # Swagger 静态资源
        if path.startswith("/docs") or path.startswith("/openapi"):
            return await call_next(request)

        # 仅保护 API 路由，静态资源/前后端分离部署不拦截
        if not path.startswith("/api/"):
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")

        # 2. 有 Bearer Token — 尝试 JWT 解析
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()

            # 2a. 匹配旧 API_TOKEN（向后兼容）
            from app.config import settings as _settings
            old_token = (_settings.api_token or "").strip()
            if old_token and token == old_token:
                # 旧 API_TOKEN 视为服务端超级管理员（而不是匿名），
                # 否则 require_admin 会把它当成未认证拒绝。
                request.state.user = {
                    "id": "api-token",
                    "role": "admin",
                    "username": "api_token",
                }
                return await call_next(request)

            # 2b. JWT 解析
            from app.config import settings
            try:
                payload = jwt.decode(
                    token, settings.jwt_secret_key,
                    algorithms=[settings.jwt_algorithm],
                    options={"verify_exp": True},
                )
                request.state.user = {
                    "id": payload["sub"],
                    "role": payload["role"],
                    "username": payload.get("username", ""),
                }

                # 管理员专属路径
                admin_only_prefixes = ("/api/v1/users", "/api/v1/messages")
                is_admin_path = any(path.startswith(p) for p in admin_only_prefixes)
                is_skill_path = path.startswith("/api/v1/skills") and method != "GET"
                # Bearer 认证的写操作一律要求管理员；
                # Agent 的匿名自注册/心跳不会进入这个分支（它们在下方第 3 步放行）。
                is_agent_write = (
                    path.startswith("/api/v1/agents") and method != "GET"
                )
                is_knowledge_write = (
                    path.startswith("/api/v1/knowledge") and method != "GET"
                )
                is_config_path = path.startswith("/api/v1/config") and method != "GET"

                needs_admin = (
                    is_admin_path or is_skill_path or is_agent_write
                    or is_knowledge_write or is_config_path
                )

                if needs_admin and payload.get("role") != "admin":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "需要管理员权限"},
                    )

                return await call_next(request)

            except jwt.ExpiredSignatureError:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Token 已过期", "code": "token_expired"},
                )
            except jwt.InvalidTokenError:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "无效的 Token"},
                )

        # 3. 无 Token — 仅允许 Agent 自注册/心跳
        if _is_agent_self_service(path, method):
            return await call_next(request)

        return JSONResponse(
            status_code=401,
            content={"detail": "需要认证，请提供 Bearer Token", "code": "unauthenticated"},
        )
