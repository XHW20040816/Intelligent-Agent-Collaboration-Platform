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

安全约束:
    - JWT 必须 type=access，refresh token 不能冒充 access token
    - 每次请求按 sub 查库校验用户状态与角色，禁用/降级立即生效，
      不依赖 token 内的角色快照
"""
import jwt
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from fastapi import Request


PUBLIC_PATHS = {
    "/health", "/api/v1/health", "/docs", "/openapi.json", "/favicon.ico",
    "/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/refresh",
    "/api/v1/auth/captcha",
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

            # 2b. JWT 解析（多密钥环，支持轮换过渡）
            from app.config import settings
            from app.core import jwt_keys
            try:
                payload = jwt_keys.decode(token)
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

            # refresh token 不能当 access token 用（HTTP 侧缺失的类型校验）
            if payload.get("type") != "access":
                return JSONResponse(
                    status_code=401,
                    content={"detail": "无效的 Token 类型", "code": "invalid_token_type"},
                )

            # 按 sub 查库：账号被禁用/角色被降级后立即生效，
            # 不再依赖 JWT 里的 role 快照（原实现只解 JWT，15 分钟内权限无法撤销）。
            from sqlalchemy import select
            from app.api.deps import async_session
            from app.models.user import User
            try:
                async with async_session() as session:
                    result = await session.execute(
                        select(User.id, User.role, User.status, User.username).where(
                            User.id == payload.get("sub")
                        )
                    )
                    row = result.first()
            except Exception as exc:
                logger.error(f"[Auth] 用户状态校验失败: {exc}")
                return JSONResponse(
                    status_code=503,
                    content={"detail": "认证服务暂不可用"},
                )

            if row is None or row.status != "active":
                return JSONResponse(
                    status_code=401,
                    content={"detail": "用户不存在或已被禁用", "code": "user_inactive"},
                )

            # 角色以数据库为准，避免 JWT 中的旧 role 继续提权
            current_role = row.role
            request.state.user = {
                "id": row.id,
                "role": current_role,
                "username": row.username or "",
            }

            # 角色-权限矩阵（配置化）：按路径/方法映射所需权限点
            from app.core.permissions import required_permission, has_permission

            needed = required_permission(path, method)
            if needed and not has_permission(current_role, needed):
                return JSONResponse(
                    status_code=403,
                    content={"detail": f"缺少权限: {needed}", "code": "forbidden"},
                )

            response = await call_next(request)
            from app.core.audit import schedule_from_request

            schedule_from_request(request, response)
            return response

        # 3. 无 Token — 仅允许 Agent 自注册/心跳
        if _is_agent_self_service(path, method):
            return await call_next(request)

        return JSONResponse(
            status_code=401,
            content={"detail": "需要认证，请提供 Bearer Token", "code": "unauthenticated"},
        )
