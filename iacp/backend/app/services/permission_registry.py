"""权限点与路径规则的数据库注册表。

设计：
- 权限点/路径规则落库后可在管理界面增删改，新增业务资源不再需要
  改代码重启；
- 进程内缓存（TTL 60s）+ Redis pubsub 失效通知：规则变更时发布
  ``perm:rules:changed``，各 worker 收到后立即失效缓存，下次请求重载；
- 未命中数据库规则时回退内置常量规则（permissions.py），保证空表
  也能正常工作。
"""
from __future__ import annotations

import asyncio
import time

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.observability import log_swallowed
from app.models.permission import PathRule, PermissionPoint

CACHE_TTL_SECONDS = 60.0
RULES_CHANNEL = "perm:rules:changed"

# 内置权限点清单：与 ROLE_PERMISSIONS 的并集对齐，seed 时幂等写入
BUILTIN_POINTS: list[dict] = [
    {"key": "user:manage", "label": "用户管理", "resource": "users"},
    {"key": "agent:manage", "label": "智能体与技能管理", "resource": "agents"},
    {"key": "knowledge:manage", "label": "知识库管理", "resource": "knowledge"},
    {"key": "config:manage", "label": "系统配置管理", "resource": "config"},
    {"key": "audit:read", "label": "审计日志查看", "resource": "audit"},
    {"key": "audit:purge", "label": "审计日志清理", "resource": "audit"},
    {"key": "message:read", "label": "消息日志查看", "resource": "messages"},
    {"key": "intent:manage", "label": "意图示例管理", "resource": "intents"},
]

_rules_cache: list[dict] | None = None
_rules_loaded_at: float = 0.0


async def seed_builtin_points(db: AsyncSession) -> None:
    """应用启动时幂等写入内置权限点（已存在则跳过）。"""
    for item in BUILTIN_POINTS:
        exists = (
            await db.execute(
                select(PermissionPoint).where(PermissionPoint.key == item["key"])
            )
        ).scalars().first()
        if exists is None:
            db.add(PermissionPoint(**item))
    await db.commit()


# ── 权限点 CRUD ────────────────────────────────────────────────────────

async def list_points(db: AsyncSession) -> list[dict]:
    rows = (
        await db.execute(select(PermissionPoint).order_by(PermissionPoint.key))
    ).scalars().all()
    return [
        {"key": r.key, "label": r.label, "resource": r.resource}
        for r in rows
    ]


async def upsert_point(db: AsyncSession, key: str, label: str, resource: str = "") -> dict:
    key = (key or "").strip()
    if not key:
        raise ValueError("权限点 key 不能为空")
    row = (
        await db.execute(select(PermissionPoint).where(PermissionPoint.key == key))
    ).scalars().first()
    if row is None:
        row = PermissionPoint(key=key, label=label or key, resource=resource or "")
        db.add(row)
    else:
        row.label = label or row.label
        row.resource = resource or row.resource
    await db.commit()
    return {"key": row.key, "label": row.label, "resource": row.resource}


async def delete_point(db: AsyncSession, key: str) -> bool:
    result = await db.execute(
        delete(PermissionPoint).where(PermissionPoint.key == key)
    )
    await db.commit()
    return result.rowcount > 0


# ── 路径规则 CRUD ──────────────────────────────────────────────────────

async def list_path_rules(db: AsyncSession) -> list[dict]:
    await ensure_loaded(db)
    return list(_rules_cache or [])


# 内置权限规则已覆盖的路径前缀：这些路径的权限由代码常量决定，不允许
# 数据库规则覆盖或禁用。否则持 config:manage 的运维管理员可把 /agents、
# /knowledge 等中间件保护的路由改成自己的权限（或直接 enabled=false），
# 实现权限模型自破。动态规则只服务于"新增业务资源"，不得改写内置保护。
_PROTECTED_PREFIXES = (
    "/api/v1/config", "/api/v1/agents", "/api/v1/skills",
    "/api/v1/users", "/api/v1/knowledge", "/api/v1/audit-logs",
    "/api/v1/messages", "/api/v1/auth",
)


def _assert_rule_allowed(prefix: str, enabled: bool) -> None:
    normalized = (prefix or "").strip().rstrip("/")
    if not normalized:
        raise ValueError("路径前缀不能为空")
    for protected in _PROTECTED_PREFIXES:
        # 既拦 protected 本身/其子路径，也拦 protected 的**前缀**：
        # `/api/v1/agent` 会以 startswith 命中 `/api/v1/agents`，
        # 只做 protected.startswith(normalized) 的反向检查才能堵住这类缩写绕过。
        if (
            normalized == protected
            or normalized.startswith(protected + "/")
            or protected.startswith(normalized)
        ):
            raise ValueError(
                f"路径 {prefix} 与内置权限规则保护的 {protected} 重叠，"
                "禁止用动态规则覆盖或禁用"
            )
    if not enabled:
        raise ValueError("禁止创建禁用状态的路径规则（会关闭该路径的权限保护）")


async def upsert_path_rule(
    db: AsyncSession,
    rule_id: str,
    prefix: str,
    method_scope: str,
    permission: str,
    enabled: bool = True,
) -> dict:
    if method_scope not in ("GET", "WRITE", "ALL"):
        raise ValueError("method_scope 必须是 GET/WRITE/ALL")
    _assert_rule_allowed(prefix, enabled)
    row = (
        await db.execute(select(PathRule).where(PathRule.id == rule_id))
    ).scalars().first()
    normalized_prefix = (prefix or "").strip().rstrip("/")
    if row is None:
        row = PathRule(
            prefix=normalized_prefix,
            method_scope=method_scope,
            permission=(permission or "").strip(),
        )
        db.add(row)
    else:
        row.prefix = normalized_prefix
        row.method_scope = method_scope
        row.permission = (permission or "").strip()
    row.enabled = bool(enabled)
    await db.commit()
    await publish_changed()
    await invalidate()
    return {"id": row.id, "prefix": row.prefix, "method_scope": row.method_scope,
            "permission": row.permission, "enabled": bool(row.enabled)}


async def delete_path_rule(db: AsyncSession, rule_id: str) -> bool:
    result = await db.execute(delete(PathRule).where(PathRule.id == rule_id))
    await db.commit()
    if result.rowcount > 0:
        await publish_changed()
        await invalidate()
        return True
    return False


# ── 缓存与动态匹配 ──────────────────────────────────────────────────────

async def invalidate() -> None:
    global _rules_cache
    _rules_cache = None


async def ensure_loaded(db: AsyncSession) -> None:
    """TTL 过期或被失效通知后重载规则缓存；中间件每个请求都会调用。"""
    global _rules_cache, _rules_loaded_at
    now = time.time()
    if _rules_cache is not None and now - _rules_loaded_at < CACHE_TTL_SECONDS:
        return
    rows = (
        await db.execute(select(PathRule).where(PathRule.enabled.is_(True)))
    ).scalars().all()
    _rules_cache = [
        {"prefix": r.prefix, "method_scope": r.method_scope, "permission": r.permission}
        for r in rows
    ]
    _rules_loaded_at = now


def dynamic_required_permission(path: str, method: str) -> tuple[bool, str | None]:
    """按数据库规则匹配（最长前缀优先）。

    返回 (命中与否, 所需权限)。命中且 permission 为空表示"登录即可"。
    """
    if _rules_cache is None:
        return False, None
    read_method = method.upper() in ("GET", "HEAD", "OPTIONS")
    best: dict | None = None
    for rule in _rules_cache:
        prefix = (rule["prefix"] or "").rstrip("/")
        # 路径边界匹配：`/api/v1/foo` 不应命中 `/api/v1/foobar`。
        if not (path == prefix or path.startswith(prefix + "/")):
            continue
        scope = rule["method_scope"]
        if scope == "GET" and not read_method:
            continue
        if scope == "WRITE" and read_method:
            continue
        if best is None or len(rule["prefix"]) > len(best["prefix"]):
            best = rule
    if best is None:
        return False, None
    return True, (best["permission"] or None)


async def publish_changed() -> None:
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        await redis.publish(RULES_CHANNEL, "1")
    except Exception as exc:
        logger.debug(f"[Perm] 发布规则失效通知失败（缓存将以 TTL 兜底）: {exc}")


async def subscribe_invalidation() -> None:
    """后台订阅规则失效通知：收到消息即失效本地缓存。

    必须走 `get_pubsub_redis()`（订阅专用池，socket_timeout=None）：业务池在
    redis-py 8 下默认 5 秒读超时，订阅空闲 5 秒就会被判超时断开，变成每 5 秒
    误重连一次、并发一帧日志。订阅中断时缓存依赖 TTL 兜底（默认 60 秒后自动
    重载），不会永久脏读；断线重连由 `subscribe_invalidation_resilient` 负责。
    """
    pubsub = None
    try:
        from app.core.redis_client import get_pubsub_redis

        redis = await get_pubsub_redis()
        pubsub = redis.pubsub()
        await pubsub.subscribe(RULES_CHANNEL)
        async for message in pubsub.listen():
            if message and message.get("type") == "message":
                await invalidate()
    except Exception as exc:
        logger.warning(f"[Perm] 规则失效订阅中断（TTL 兜底生效）: {exc}")
    finally:
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception as exc:  # noqa: BLE001
                log_swallowed(__name__, "perm_pubsub_close", exc, level="debug")


async def subscribe_invalidation_resilient() -> None:
    """订阅的重连包装：Redis 抖动或重启后退避重试，取消时干净退出。"""
    while True:
        try:
            await subscribe_invalidation()
        except asyncio.CancelledError:
            raise
        await asyncio.sleep(5)
