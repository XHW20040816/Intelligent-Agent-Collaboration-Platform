"""
API 认证中间件 — Bearer JWT 鉴权。

权限矩阵:
    公开（免鉴权）:
        /health, /api/v1/health, /docs, /openapi.json, /favicon.ico
        /api/v1/auth/register, /api/v1/auth/login, /api/v1/auth/refresh
        /api/v1/ws
    匿名（Agent 进程无用户凭据，改由接口自身校验任务令牌）:
        POST /api/v1/agents
        POST /api/v1/agents/{id}/heartbeat
        /api/v1/llm/*（/llm/chat 与 OpenAI 兼容的 /llm/v1/chat/completions）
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
    - 浏览器主通道为 HttpOnly Cookie（同源自动携带），Bearer 头
      保留给脚本/Agent/测试；两者同时提供时 Bearer 优先
"""
import jwt
from fastapi import Request
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.auth_cookies import ACCESS_COOKIE

PUBLIC_PATHS = {
    "/health", "/api/v1/health", "/docs", "/openapi.json", "/favicon.ico",
    "/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/refresh",
    "/api/v1/auth/captcha",
    # 恢复码登录：验证器丢失时的唯一自救入口，本身就是"未登录"状态。
    # 不放行会在中间件直接 401，handler 永远走不到，功能等于不存在。
    "/api/v1/auth/totp/recovery",
    # 注销仅凭 refresh_token 本身即可完成，access token 过期时也应可用
    "/api/v1/auth/logout",
    "/api/v1/ws",
}


def _extract_token(request: Request) -> str:
    """取会话 token：Bearer 优先，其次 HttpOnly Cookie（浏览器主通道）。"""
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = (request.cookies.get(ACCESS_COOKIE) or "").strip()
    return token


async def _load_active_user(payload: dict) -> dict | None:
    """按 JWT 的 sub 查库，返回仍有效的用户；异常/不存在/被禁用返回 None。"""
    from sqlalchemy import select

    from app.db import async_session
    from app.models.user import User

    try:
        async with async_session() as session:
            result = await session.execute(
                select(User.id, User.role, User.status, User.username, User.token_version).where(
                    User.id == payload.get("sub")
                )
            )
            row = result.first()
    except Exception as exc:
        logger.error(f"[Auth] 用户状态校验失败: {exc}")
        return None
    if row is None or row.status != "active":
        return None
    if int(payload.get("tv", 0) or 0) != int(row.token_version or 0):
        # 改密/重置密码后自增 token_version，旧 token 立即失效
        return None
    return {"id": row.id, "role": row.role, "username": row.username or ""}


async def _try_session_user(request: Request) -> dict | None:
    """尽力解析会话用户，任何失败都返回 None（绝不影响匿名自服务请求）。

    Agent 自注册/心跳与 LLM 代理在中间件层被整体放行，但管理员在页面上
    调用的也是这些路径。若这里不解析会话，`request.state.user` 永远为空，
    `_is_admin_request()` 恒为 False——管理员注册 Agent 时提交的 api_key 与
    base_url 会被当作匿名自注册静默丢弃。
    """
    token = _extract_token(request)
    if not token:
        return None
    from app.core import jwt_keys

    try:
        payload = jwt_keys.decode(token)
    except Exception:
        return None
    if payload.get("type") != "access":
        return None
    return await _load_active_user(payload)


def _is_agent_self_service(path: str, method: str) -> bool:
    """Agent 进程的注册与心跳：无用户凭据，保持匿名。"""
    if method != "POST":
        return False
    if path == "/api/v1/agents":
        return True
    if path.startswith("/api/v1/agents/") and path.endswith("/heartbeat"):
        return True
    # Agent 用短期任务令牌调用后端 LLM 代理（令牌由接口自身校验，type=agent_llm，
    # 不是用户会话的 access token）。整段前缀都要放行：
    #   /llm/chat                     平台简化协议（X-Agent-Task-Token）
    #   /llm/v1/chat/completions      OpenAI 兼容壳，CrewAI/litellm 固定用
    #                                 Authorization: Bearer <任务令牌> —— 若这里不
    #                                 放行，中间件会拿它当 access token 校验并
    #                                 回 401「无效的 Token 类型」，框架层只看到
    #                                 "认证失败"，整条流水线静默回退。
    if path.startswith("/api/v1/llm/"):
        return True
    return False


class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        method = request.method
        # 公开路径按去尾斜杠后的路径比较：/api/v1/auth/login/ 与 /login 等价，
        # 否则中间件会先回 401，FastAPI 的 307 重定向永远走不到。
        normalized = path.rstrip("/") or "/"

        # 1. 公开路径直接放行
        if normalized in PUBLIC_PATHS:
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

        # 2. Agent 自服务与 LLM 代理：它们用接口自己的任务令牌鉴权，不走会话 JWT。
        #    必须在解析 Bearer 之前放行 —— litellm（CrewAI 底层）固定发
        #    Authorization: Bearer <任务令牌>，先按 access token 校验就会 401
        #    「无效的 Token 类型」，框架层只看到"认证失败"然后静默回退。
        #    判定顺序错了，等于这条链路永远进不去。
        if _is_agent_self_service(normalized, method):
            # LLM 代理只认任务令牌，会话身份没有意义，不必多查一次库。
            if not path.startswith("/api/v1/llm/"):
                # 匿名调用方（Agent 进程）不受影响；带会话的调用方（管理员在
                # 页面注册 Agent）要把身份挂到 request.state，否则接口里的
                # _is_admin_request() 永远是 False，管理员提交的密钥会被丢弃。
                user = await _try_session_user(request)
                if user is not None:
                    request.state.user = user
            return await call_next(request)

        # 3. 取 token：Bearer 优先，其次 HttpOnly Cookie（浏览器主通道）
        token = _extract_token(request)

        # 3a. JWT 解析（多密钥环，支持轮换过渡）
        if token:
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

            from app.db import async_session
            from app.models.user import User
            from app.services.permission_registry import ensure_loaded
            try:
                async with async_session() as session:
                    result = await session.execute(
                        select(
                            User.id, User.role, User.status, User.username, User.token_version
                        ).where(User.id == payload.get("sub"))
                    )
                    row = result.first()
                    # 规则缓存 TTL/失效通知兜底：必须复用这个尚未关闭的会话。
                    # 在 with 之外调用会拿到已关闭的 session（隐式重开事务且不释放），
                    # 异常更不能静默吞掉——权限规则是安全边界，加载失败要留痕。
                    try:
                        await ensure_loaded(session)
                    except Exception as exc:
                        logger.warning(
                            f"[Auth] 权限规则加载失败，本请求回退内置规则: {exc}"
                        )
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

            if int(payload.get("tv", 0) or 0) != int(row.token_version or 0):
                # 改密/重置密码后自增 token_version：旧 access token 立即作废，
                # 前端收到 401 会走 refresh 换新 token（新 token 带新 tv）。
                return JSONResponse(
                    status_code=401,
                    content={"detail": "凭据已失效，请重新登录", "code": "token_revoked"},
                )

            # 角色以数据库为准，避免 JWT 中的旧 role 继续提权
            current_role = row.role
            request.state.user = {
                "id": row.id,
                "role": current_role,
                "username": row.username or "",
            }

            # 角色-权限矩阵（配置化）：按路径/方法映射所需权限点
            from app.core.permissions import has_permission, required_permission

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

        # 4. 无 Token — 只有 Agent 自服务与 LLM 代理这两类，上面已经放行过；
        #    走到这里说明是普通业务接口，直接拒绝。
        return JSONResponse(
            status_code=401,
            content={"detail": "需要认证，请提供 Bearer Token", "code": "unauthenticated"},
        )
