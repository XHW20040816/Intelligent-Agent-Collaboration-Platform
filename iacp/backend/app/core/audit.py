"""结构化审计日志：管理员/运维写操作的留痕与查询。"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.observability import log_swallowed
from app.models.audit_log import AuditLog


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


_TARGET_RE = re.compile(r"^/api/v1/([a-zA-Z0-9_-]+)")

# asyncio 只对任务持弱引用，不保存强引用时后台审计任务可能在执行前被 GC。
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def parse_target(path: str) -> tuple[str, str]:
    """从路径推断资源类型与 id：/api/v1/users/xxx/status → (users, xxx)。"""
    m = _TARGET_RE.match(path)
    if not m:
        return "", ""
    resource = m.group(1)
    rest = path[m.end():].strip("/")
    parts = [p for p in rest.split("/") if p]
    target_id = parts[0] if parts else ""
    return resource, target_id


async def record(
    db: AsyncSession,
    *,
    actor_id: str,
    actor_name: str,
    actor_role: str,
    action: str,
    target_type: str = "",
    target_id: str = "",
    detail: dict | str | None = None,
    status_code: int = 200,
    ip: str = "",
    request_id: str = "",
    commit: bool = True,
) -> AuditLog:
    if isinstance(detail, dict):
        detail_text = json.dumps(detail, ensure_ascii=False, default=str)
    else:
        detail_text = str(detail or "")
    row = AuditLog(
        actor_id=actor_id or "",
        actor_name=actor_name or "",
        actor_role=actor_role or "",
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail_text,
        status_code=status_code,
        ip=ip,
        request_id=request_id,
    )
    # 哈希链必须在 flush 前盖戳。seal 先读链尾再写入，无锁时并发事务会拿到
    # 同一个 prev_hash，verify() 会误报"被篡改"；因此整段（读链尾→盖戳→提交）
    # 用 Redis 分布式锁串行化。锁失败只降级，不阻断业务审计主流程。
    from app.core.redis_client import acquire_lock, release_lock

    lock_token = await acquire_lock(
        "audit:chain:seal", ttl_seconds=15, retry_times=10, retry_delay=0.05
    )
    try:
        try:
            from app.services.audit_chain import seal

            await seal(db, row)
        except Exception as exc:
            logger.warning(f"[Audit] 计算链式哈希失败: {exc}")
        db.add(row)
        if commit:
            await db.commit()
            await db.refresh(row)
        return row
    finally:
        if lock_token:
            await release_lock("audit:chain:seal", lock_token)


async def record_background(
    *,
    actor_id: str,
    actor_name: str,
    actor_role: str,
    action: str,
    target_type: str = "",
    target_id: str = "",
    detail: dict | str | None = None,
    status_code: int = 200,
    ip: str = "",
    request_id: str = "",
) -> None:
    """独立会话写入，供中间件在响应后异步调用；失败只记 warning。"""
    try:
        from app.db import async_session

        async with async_session() as session:
            await record(
                session,
                actor_id=actor_id,
                actor_name=actor_name,
                actor_role=actor_role,
                action=action,
                target_type=target_type,
                target_id=target_id,
                detail=detail,
                status_code=status_code,
                ip=ip,
                request_id=request_id,
            )
    except Exception as exc:  # pragma: no cover - 观测失败不影响业务
        logger.warning(f"[Audit] 写入审计日志失败: {exc}")


def build_changes(before: dict | None, after: dict | None, fields: list[str] | None = None,
                  redact: set[str] | None = None) -> dict:
    """字段级前后值 diff；敏感字段只记录“已变更”，不落明文。"""
    before = before or {}
    after = after or {}
    redacted = redact or set()
    keys = fields if fields is not None else sorted(set(before) | set(after))
    changes: dict[str, dict] = {}
    for key in keys:
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if key in redacted:
            changes[key] = {"before": "***" if old else "", "after": "***" if new else "", "redacted": True}
        else:
            changes[key] = {"before": old, "after": new}
    return changes


async def record_change(
    db: AsyncSession,
    *,
    actor: dict,
    action: str,
    target_type: str,
    target_id: str,
    before: dict | None,
    after: dict | None,
    fields: list[str] | None = None,
    redact: set[str] | None = None,
    ip: str = "",
    request_id: str = "",
    commit: bool = True,
) -> AuditLog:
    changes = build_changes(before, after, fields, redact)
    return await record(
        db,
        actor_id=str(actor.get("id") or ""),
        actor_name=str(actor.get("username") or ""),
        actor_role=str(actor.get("role") or ""),
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail={"changes": changes},
        ip=ip,
        request_id=request_id,
        commit=commit,
    )


async def list_logs(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    action: str = "",
    target_type: str = "",
    actor_id: str = "",
) -> dict:
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    stmt = stmt.order_by(AuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": r.id,
                "actor_id": r.actor_id,
                "actor_name": r.actor_name,
                "actor_role": r.actor_role,
                "action": r.action,
                "target_type": r.target_type,
                "target_id": r.target_id,
                "detail": r.detail,
                "status_code": r.status_code,
                "ip": r.ip,
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in rows
        ],
    }


def schedule_from_request(request, response) -> None:
    """中间件调用：写操作且已认证时，异步落一条审计记录。"""
    try:
        user = getattr(request.state, "user", None)
        if not user:
            return
        method = request.method.upper()
        path = request.url.path
        if method not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        if not path.startswith("/api/v1/") or path.startswith("/api/v1/auth"):
            return
        target_type, target_id = parse_target(path)
        if not target_type:
            return
        action = f"{method} {target_type}"
        ip = ""
        try:
            if settings.trust_proxy_headers:
                ip = (
                    request.headers.get("x-real-ip")
                    or (request.headers.get("x-forwarded-for") or "").split(",")[-1].strip()
                    or (request.client.host if request.client else "")
                )
            else:
                # 未声明可信代理时只记录 TCP 对端地址，避免伪造头污染审计溯源
                ip = request.client.host if request.client else ""
        except Exception as exc:
            log_swallowed(__name__, "schedule_from_request", exc, level="warning")
        _spawn_background(
            record_background(
                actor_id=str(user.get("id") or ""),
                actor_name=str(user.get("username") or ""),
                actor_role=str(user.get("role") or ""),
                action=action,
                target_type=target_type,
                target_id=target_id,
                detail={"path": path, "method": method},
                status_code=getattr(response, "status_code", 200),
                ip=ip,
                request_id=request.headers.get("x-request-id", ""),
            )
        )
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[Audit] 无法调度审计写入: {exc}")
