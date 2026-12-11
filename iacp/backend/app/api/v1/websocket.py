"""
WebSocket 端点 — 实时推送任务和子任务状态变更。

使用 Redis Pub/Sub 作为消息总线，WebSocket 作为前端通道。
客户端连接后同时订阅 task_status 和 subtask_status 两个频道。
"""
import asyncio
import json
import time
from contextlib import suppress
from uuid import uuid4

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger
from sqlalchemy import select
from starlette.websockets import WebSocketState

from app.config import settings
from app.core import jwt_keys
from app.core.auth_cookies import ACCESS_COOKIE
from app.core.observability import log_swallowed
from app.core.origin_guard import allowed_origins
from app.core.redis_client import (
    CHANNEL_SUBTASK_STATUS,
    CHANNEL_SUBTASK_STREAM,
    CHANNEL_TASK_STATUS,
    get_pubsub_redis,
    get_redis,
    subscribe_channel,  # noqa: F401 - 保留给测试/外部订阅复用
)
from app.db import async_session
from app.models.task import Task

router = APIRouter(tags=["websocket"])


# 名额集合的空闲过期时间：进程被强杀/网络分区导致 finally 没机会执行时，
# 整个集合最多这么久后自动消失，账号不会被残留计数永久锁死。
_WS_SLOT_TTL = 300

# 不占真实名额的兜底返回值（限额关闭 / Redis 不可用）
_NO_SLOT = ("disabled", "degraded")


async def _acquire_ws_slot(user_id: str) -> str | None:
    """占用一个连接名额，返回名额标识；超限返回 None。

    用 Redis Set 记录在线名额（成员是随机 slot id）而不是单纯计数器：
    正常断开时按 slot 精确 SREM，进程被强杀时整个 Set 在 _WS_SLOT_TTL 后
    自动过期，不会像 INCR/DECR 那样泄漏出「永远差几个名额」的死锁。
    Redis 不可用时放行（避免全站断线）。
    """
    limit = settings.ws_max_connections_per_user
    if limit <= 0:
        return "disabled"
    key = f"ws:conn:{user_id}"
    slot = uuid4().hex
    try:
        r = await get_redis()
        await r.sadd(key, slot)
        await r.expire(key, _WS_SLOT_TTL)
        if await r.scard(key) > limit:
            await r.srem(key, slot)
            return None
        return slot
    except Exception as exc:
        logger.warning(f"[WebSocket] 连接计数不可用，放行: {exc}")
        return "degraded"


async def _release_ws_slot(user_id: str, slot: str) -> None:
    if slot in _NO_SLOT:
        return
    key = f"ws:conn:{user_id}"
    try:
        r = await get_redis()
        await r.srem(key, slot)
    except Exception as exc:
        log_swallowed(__name__, "_release_ws_slot", exc, level="warning")


async def _touch_ws_slot(user_id: str, slot: str) -> None:
    """保活期间续期名额集合，避免活跃连接被自身的 TTL 过期掉。"""
    if slot in _NO_SLOT:
        return
    try:
        r = await get_redis()
        await r.expire(f"ws:conn:{user_id}", _WS_SLOT_TTL)
    except Exception as exc:
        log_swallowed(__name__, "_touch_ws_slot", exc, level="warning")


def _ws_token(websocket: WebSocket) -> tuple[str, bool]:
    """读取客户端 token。

    优先级：`Sec-WebSocket-Protocol: iacp-auth, <token>`（显式传递）→
    HttpOnly Cookie（浏览器同源握手自动携带，前端主通道）。

    不再接受 `?token=`：URL 会进入代理日志与浏览器历史，令牌容易被旁路
    泄露；前端已统一走 Cookie。

    返回 (token, 是否来自子协议)。
    """
    raw = websocket.headers.get("sec-websocket-protocol", "")
    protocols = [p.strip() for p in raw.split(",") if p.strip()]
    if len(protocols) >= 2 and protocols[0] == "iacp-auth":
        return protocols[1], True
    cookie_token = (websocket.cookies.get(ACCESS_COOKIE) or "").strip()
    if cookie_token:
        return cookie_token, False
    return "", False


async def _ws_user(token: str) -> dict | None:
    """校验 WebSocket 连接的 access token，并查库确认账号仍有效。

    与 HTTP 中间件一致：禁用用户/角色降级应立即反映到 WebSocket 权限上。
    """
    if not token:
        return None

    try:
        payload = jwt_keys.decode(token)
    except jwt.InvalidTokenError:
        return None

    if payload.get("type") != "access":
        return None

    # 按 sub 查库校验用户当前状态与角色，不信任 JWT 里的角色快照
    try:
        from app.models.user import User
        async with async_session() as session:
            result = await session.execute(
                select(
                    User.id, User.role, User.status, User.username, User.token_version
                ).where(User.id == payload.get("sub"))
            )
            row = result.first()
    except Exception as e:
        logger.error(f"[WebSocket] 用户状态校验失败: {e}")
        return None

    if row is None or row.status != "active":
        return None
    if int(payload.get("tv", 0) or 0) != int(row.token_version or 0):
        # 与 HTTP 中间件一致：改密/重置密码后旧 access token 立即失效，
        # 否则旧 token 还能建 WS 连接继续收任务事件，直到 15 分钟自然过期。
        return None
    return {
        "id": row.id,
        "role": row.role,
        "username": row.username or "",
    }


# 权限缓存 10s：禁用/降权最长 10 秒生效，同时避免每条事件都查库。
_AUTH_CACHE_TTL = 10.0

# 连接保活：服务端每 30s 下发一次应用层 ping，客户端回 pong（或任意消息）。
# 90s 收不到任何客户端数据就关闭连接——半开连接（休眠/网络切换/拔网线）
# 没有 FIN，服务端不会收到 WebSocketDisconnect，会永久占用 2 个 Redis
# 订阅连接，积累到连接池上限后新用户就收不到实时事件了。
_WS_PING_INTERVAL = 10.0
_WS_IDLE_TIMEOUT = 90.0


async def _may_receive(event: dict, user: dict, cache: dict[str, tuple[bool, float]]) -> bool:
    """普通用户只能收到自己任务的事件；管理员可接收全部。

    `cache` 是连接级缓存（task_id -> (allowed, expire_at)），避免每个事件都查库。
    """
    if user.get("role") == "admin":
        return True
    task_id = event.get("task_id")
    if not task_id:
        return False

    now = time.monotonic()
    cached = cache.get(task_id)
    if cached and cached[1] > now:
        return cached[0]

    async with async_session() as session:
        result = await session.execute(
            select(Task.id).where(Task.id == task_id, Task.owner_id == user.get("id"))
        )
        allowed = result.scalar_one_or_none() is not None

    if len(cache) > 512:
        # 清理过期项，避免长时间连接无限增长
        for key in [k for k, (_, exp) in cache.items() if exp <= now]:
            cache.pop(key, None)
    cache[task_id] = (allowed, now + _AUTH_CACHE_TTL)
    return allowed


async def _ws_snapshot(user: dict) -> list[dict]:
    """连接建立时下发一次任务快照，客户端据此对齐断线期间的状态。"""
    try:
        async with async_session() as session:
            stmt = select(
                Task.id,
                Task.status,
                Task.runtime_profile,
                Task.engine_version,
                Task.execution_id,
                Task.state_version,
            ).order_by(Task.updated_at.desc()).limit(100)
            if user.get("role") != "admin":
                stmt = stmt.where(Task.owner_id == user.get("id"))
            rows = (await session.execute(stmt)).all()
        return [
            {
                "task_id": row.id,
                "status": row.status,
                "runtime_profile": row.runtime_profile or "flash",
                "engine_version": row.engine_version or "flash-dag-v1",
                "execution_id": row.execution_id,
                "state_version": int(row.state_version or 0),
            }
            for row in rows
        ]
    except Exception as exc:  # noqa: BLE001 - 快照失败不阻断实时通道
        logger.warning(f"[WebSocket] 任务快照生成失败: {exc}")
        return []


@router.websocket("/ws")
async def websocket_status(
    websocket: WebSocket,
):
    """WebSocket 实时状态推送。

    连接需携带 access token：优先 `Sec-WebSocket-Protocol: iacp-auth, <token>`，
    其次 HttpOnly Cookie（浏览器同源握手自动携带）；不接受 URL 查询参数
    传递令牌，未通过校验直接以 1008 关闭。
    连接后自动订阅 task_status、subtask_status 与 subtask_stream（生成增量）
    三个 Redis 频道，普通用户只会收到自己任务的事件。
    """
    token, via_subprotocol = _ws_token(websocket)
    user = await _ws_user(token)
    if user is None:
        await websocket.close(code=1008)
        return

    # 连接数闸门：每条连接开一个 Redis pubsub，无上限可被单账号耗尽。
    user_key = str(user.get("id") or "anonymous")
    ws_slot = await _acquire_ws_slot(user_key)
    if ws_slot is None:
        logger.warning(f"[WebSocket] 用户连接数超限: {user.get('username')}")
        await websocket.close(code=1008)
        return

    # 跨站握手校验：WS Cookie 不受 SameSite 约束（握手不是 HTTP 导航），
    # 带 Origin 但不在白名单的握手直接 1008；无 Origin 的脚本客户端不受影响。
    origin = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        allowed = {o.lower() for o in allowed_origins(websocket.headers.get("host", ""))}
        if origin.lower() not in allowed:
            logger.warning(f"[WebSocket] 拒绝跨站来源握手: {origin}")
            await _release_ws_slot(user_key, ws_slot)
            await websocket.close(code=1008)
            return

    await websocket.accept(subprotocol="iacp-auth" if via_subprotocol else None)
    logger.info(f"[WebSocket] 客户端已连接: {user.get('username')}")

    auth_cache: dict[str, tuple[bool, float]] = {}
    send_lock = asyncio.Lock()

    async def safe_send(payload: dict) -> None:
        # 两个频道转发协程与保活协程会并发发送，加锁避免帧交错
        async with send_lock:
            await websocket.send_json(payload)

    # 先订阅、后发快照：快照查询期间发生的事件仍会被 Redis 缓冲下来，
    # 避免"快照已生成、订阅尚未建立"的丢事件窗口。
    pubsub = None
    try:
        r = await get_pubsub_redis()
        pubsub = r.pubsub()
        await pubsub.subscribe(
            CHANNEL_TASK_STATUS, CHANNEL_SUBTASK_STATUS, CHANNEL_SUBTASK_STREAM
        )
    except Exception as exc:  # noqa: BLE001 - 订阅失败仍可下发快照
        logger.warning(f"[WebSocket] 实时频道订阅失败: {exc}")
        pubsub = None

    await safe_send({"type": "snapshot", "tasks": await _ws_snapshot(user)})

    async def forward_messages():
        """从已订阅的 pubsub 读取消息并转发到 WebSocket。"""
        if pubsub is None:
            return
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                channel = message.get("channel")
                if isinstance(channel, bytes):
                    channel = channel.decode()
                try:
                    event = json.loads(message.get("data"))
                except Exception:
                    continue
                if not await _may_receive(event, user, auth_cache):
                    continue
                event["_channel"] = channel
                await safe_send(event)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[WebSocket] 消息转发异常: {e}")

    async def keepalive():
        try:
            while True:
                await asyncio.sleep(_WS_PING_INTERVAL)
                # 长连接期间也要复查账号状态：禁用/角色变更应立即生效，
                # 不能等客户端主动断开或空闲超时才回收。
                current = await _ws_user(token)
                if current is None:
                    logger.info("[WebSocket] 用户已禁用或失效，关闭连接")
                    await websocket.close(code=1008)
                    return
                if current.get("role") != user.get("role"):
                    user.update(current)
                    auth_cache.clear()
                await _touch_ws_slot(user_key, ws_slot)
                await safe_send({"type": "ping"})
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log_swallowed(__name__, "keepalive", exc, level="warning")

    tasks = [
        asyncio.create_task(forward_messages()),
        asyncio.create_task(keepalive()),
    ]

    try:
        # 保持连接，等待客户端消息（作为心跳/保活应答）
        while True:
            try:
                data = await asyncio.wait_for(
                    websocket.receive_text(), timeout=_WS_IDLE_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.info("[WebSocket] 客户端长时间无响应，关闭连接以回收订阅资源")
                break
            if data == "ping":
                await safe_send({"type": "pong"})
    except WebSocketDisconnect:
        logger.info("[WebSocket] 客户端已断开")
    except Exception as exc:  # pragma: no cover - 连接异常兜底
        log_swallowed(__name__, "websocket_status", exc, level="warning")  # pragma: no cover
    finally:
        for task in tasks:
            task.cancel()
        # 等待任务取消完成
        await asyncio.gather(*tasks, return_exceptions=True)
        if pubsub is not None:
            try:
                await pubsub.unsubscribe()
                close = getattr(pubsub, "aclose", None) or pubsub.close
                await close()
            except Exception as exc:  # pragma: no cover - 订阅清理失败
                log_swallowed(
                    __name__, "websocket_status", exc, level="warning"
                )  # pragma: no cover
        await _release_ws_slot(user_key, ws_slot)
        # 客户端已断开时 Starlette 已经发过 websocket.close，再关一次会抛
        # RuntimeError("Unexpected ASGI message 'websocket.close' ...")，
        # 表现为每次正常断开都打一条无害的 WARNING，掩盖真正的异常。先看状态再关。
        if websocket.client_state == WebSocketState.CONNECTED:
            with suppress(Exception):
                await websocket.close()
