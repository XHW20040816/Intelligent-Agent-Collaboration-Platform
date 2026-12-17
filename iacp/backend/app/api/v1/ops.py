"""可观测性指标、成本预算与告警运维端点（实施方案 12.1 扩展）。

三类端点，共同点是**只给管理员**，且都跑在只读通道上：

- ``GET /ops/metrics``：分档任务成功率、Outbox 发布延迟、幂等规模、跨档隔离；
- ``GET /ops/usage`` / ``PUT /ops/usage/budget``：token/金额用量与租户月度硬配额；
- ``GET /ops/alerts/rules`` / ``POST /ops/alerts/evaluate`` / ``GET /ops/alerts/events``：
  告警规则、手动触发一次评估投递、最近事件。

聚合查询走 ``read_session``（配了只读库就分离，没配则等价于主库），结果可按
``OPS_METRICS_CACHE_TTL_SECONDS`` 缓存；预算与规则的**写入**始终走主库。
"""
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.api.deps import require_user
from app.config import settings
from app.core.observability import swallowed_counts
from app.core.time_utils import iso_utc
from app.db import async_session, read_session
from app.services.alerting import ensure_default_rules, evaluate_and_dispatch
from app.services.stats_cache import cached_json, invalidate
from app.services.usage_meter import (
    budget_state,
    get_budget,
    state_to_dict,
    usage_summary,
)

router = APIRouter(prefix="/ops", tags=["ops"])

_TERMINAL = ("completed", "failed", "cancelled")

_ADMIN_ONLY = "仅管理员可执行该操作"


def _require_admin(request: Request) -> dict:
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail=_ADMIN_ONLY)
    return user


async def _redis_or_none():
    """Redis 是加速器不是依赖：连不上就返回 None，各调用点自行降级。"""
    try:
        from app.core.redis_client import get_redis

        return await get_redis()
    except Exception:  # noqa: BLE001 - 指标/缓存降级，不影响主流程
        return None


async def _neo4j_sync(redis) -> dict | None:
    if redis is None:
        return None
    try:
        from app.workers.neo4j_worker import NEO4J_LAST_SYNC_KEY

        raw = await redis.get(NEO4J_LAST_SYNC_KEY)
        if not raw:
            return None
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        last = datetime.fromisoformat(text)
        if last.tzinfo is not None:
            last = last.astimezone(timezone.utc).replace(tzinfo=None)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return {"at": text, "lag_seconds": round((now - last).total_seconds(), 1)}
    except Exception:  # noqa: BLE001 - Redis 不可用/时间戳异常时指标缺省
        return None


async def metrics_snapshot(db, redis=None) -> dict:
    """聚合指标快照。``/ops/alerts/evaluate`` 复用同一份快照，规则与面板同源。"""
    from sqlalchemy import func

    from app.models.pro import IdempotencyRecord, OutboxEvent
    from app.models.task import Task as TaskModel

    rows = (
        await db.execute(
            select(
                TaskModel.runtime_profile,
                TaskModel.status,
                func.count(TaskModel.id),
            ).group_by(TaskModel.runtime_profile, TaskModel.status)
        )
    ).all()
    by_profile: dict[str, dict] = {}
    for profile, status, count in rows:
        bucket = by_profile.setdefault(
            str(profile or "flash"),
            {"total": 0, "by_status": {}, "success_rate": 0.0},
        )
        bucket["total"] += int(count)
        bucket["by_status"][str(status)] = int(count)
    for bucket in by_profile.values():
        done = sum(bucket["by_status"].get(s, 0) for s in ("completed", "failed"))
        bucket["success_rate"] = (
            round(bucket["by_status"].get("completed", 0) / done, 4) if done else 0.0
        )

    outbox_rows = (
        await db.execute(
            select(OutboxEvent.status, func.count(OutboxEvent.event_id)).group_by(
                OutboxEvent.status
            )
        )
    ).all()
    outbox = {str(status): int(count) for status, count in outbox_rows}
    latency_rows = (
        await db.execute(
            select(OutboxEvent.created_at, OutboxEvent.published_at)
            .where(OutboxEvent.status == "published")
            .order_by(OutboxEvent.published_at.desc())
            .limit(200)
        )
    ).all()
    latencies = [
        (pub - created).total_seconds()
        for created, pub in latency_rows
        if created and pub and pub >= created
    ]
    outbox_latency = {
        "samples": len(latencies),
        "avg_seconds": round(sum(latencies) / len(latencies), 3) if latencies else None,
        "max_seconds": round(max(latencies), 3) if latencies else None,
    }

    idempotent_total = (
        await db.execute(select(func.count(IdempotencyRecord.idempotency_key)))
    ).scalar() or 0

    cross_profile_rows = (
        await db.execute(
            select(func.count(func.distinct(OutboxEvent.aggregate_id)))
            .select_from(OutboxEvent)
            .join(TaskModel, TaskModel.id == OutboxEvent.aggregate_id)
            .where(TaskModel.runtime_profile != "pro")
        )
    ).scalar() or 0

    swallowed = swallowed_counts()
    return {
        "generated_at": iso_utc(datetime.now(timezone.utc)),
        "tasks_by_profile": by_profile,
        "outbox": {"by_status": outbox, "publish_latency": outbox_latency},
        "idempotency_records": int(idempotent_total),
        "cross_profile_violations": int(cross_profile_rows),
        "neo4j_sync": await _neo4j_sync(redis),
        "swallowed_exceptions": swallowed,
        # 规则里用扁平总量更好写（点号路径不能求和），与上表同源
        "swallowed_exceptions_total": sum(swallowed.values()),
    }


@router.get("/metrics")
async def ops_metrics(request: Request):
    _require_admin(request)
    redis = await _redis_or_none()

    async def produce() -> dict:
        async with read_session() as db:
            return await metrics_snapshot(db, redis)

    return await cached_json(
        redis, "ops_metrics", settings.ops_metrics_cache_ttl_seconds, produce
    )


# ─── 成本计量与预算 ────────────────────────────────────────────────────


class BudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(..., min_length=1, max_length=64)
    monthly_limit: float = Field(..., ge=0)
    currency: str = Field(default="CNY", max_length=8)
    enabled: bool = True
    note: str | None = Field(default=None, max_length=200)


@router.get("/usage")
async def ops_usage(request: Request, owner_id: str | None = None, days: int = 30):
    """用量汇总 + 预算水位。``days`` 只影响汇总窗口，不影响预算（按自然月）。"""
    _require_admin(request)
    redis = await _redis_or_none()
    async with read_session() as db:
        summary = await usage_summary(db, owner_id=owner_id, days=days)
        state = await budget_state(db, owner_id, redis=redis)
    return {"summary": summary, "budget": state_to_dict(state)}


# ─── 图投影对账与重建 ──────────────────────────────────────────────────


@router.get("/graph")
async def ops_graph(request: Request):
    """图投影一致性：事实侧应有 vs 图里实有，缺失/孤儿与最近一次对账。"""
    _require_admin(request)
    from app.services import graph_projection

    async with read_session() as db:
        state = await graph_projection.inspect(db)
    state["last_reconcile"] = await graph_projection.last_reconcile()
    return state


@router.post("/graph/rebuild")
async def ops_graph_rebuild(request: Request, ontology: bool = True):
    """从 PostgreSQL 重建图投影，返回重建前后计数与幂等验证。

    ``ontology=true`` 时先按 Ontology/文章主数据重建知识图（沿用既有
    ``rebuild_graph_projection``），再补运行期 ``agent:*`` 概念与执行图。
    两条路径都只读 PostgreSQL，不依赖 Kafka 保留期。
    """
    _require_admin(request)
    from app.services import graph_projection

    async with async_session() as db:
        ontology_result = None
        if ontology and settings.neo4j_enabled:
            from app.pro.extensions import rebuild_graph_projection

            ontology_result = await rebuild_graph_projection()
        runtime_result = await graph_projection.rebuild(
            db, verify=True, trigger="manual"
        )
    return {
        "ok": bool(runtime_result.get("ok")) and (
            ontology_result is None or bool(ontology_result.get("enabled"))
        ),
        "ontology": ontology_result,
        "runtime": runtime_result,
    }


@router.put("/usage/budget")
async def ops_set_budget(request: Request, data: BudgetUpdate):
    """设置/更新租户月度上限。写主库后清掉统计缓存，下一次读取立刻生效。"""
    _require_admin(request)
    from app.models.billing import TenantBudget

    async with async_session() as db:
        budget = await get_budget(db, data.owner_id)
        if budget is None:
            budget = TenantBudget(owner_id=data.owner_id)
            db.add(budget)
        budget.monthly_limit = Decimal(str(data.monthly_limit))
        budget.currency = data.currency
        budget.enabled = data.enabled
        budget.note = data.note
        await db.commit()

    redis = await _redis_or_none()
    await invalidate(redis, "ops_usage", "ops_metrics")
    return {
        "owner_id": data.owner_id,
        "monthly_limit": data.monthly_limit,
        "currency": data.currency,
        "enabled": data.enabled,
    }


# ─── 告警规则通道 ──────────────────────────────────────────────────────


def _rule_to_dict(rule) -> dict:
    return {
        "name": rule.name,
        "metric": rule.metric,
        "comparator": rule.comparator,
        "threshold": float(rule.threshold or 0.0),
        "severity": rule.severity,
        "channels": list(rule.channels or []),
        "on_call": list(rule.on_call or []),
        "cooldown_seconds": int(rule.cooldown_seconds or 0),
        "enabled": bool(rule.enabled),
        "note": rule.note,
    }


@router.get("/alerts/rules")
async def ops_alert_rules(request: Request):
    _require_admin(request)
    from app.models.alert import AlertRule

    async with async_session() as db:
        created = await ensure_default_rules(db)
        if created:
            await db.commit()
        rules = (await db.execute(select(AlertRule).order_by(AlertRule.name))).scalars().all()
    return {
        "seeded": created,
        "rules": [_rule_to_dict(rule) for rule in rules],
    }


@router.post("/alerts/evaluate")
async def ops_alert_evaluate(request: Request):
    """手动触发一次"取指标 → 判规则 → 投递 → 落事件"。定时任务/外部巡检调这里。"""
    _require_admin(request)
    redis = await _redis_or_none()
    async with async_session() as db:
        snapshot = await metrics_snapshot(db, redis)
        result = await evaluate_and_dispatch(db, snapshot, redis=redis)
        await db.commit()
    return result


@router.get("/alerts/events")
async def ops_alert_events(request: Request, limit: int = 50):
    _require_admin(request)
    from app.models.alert import AlertEvent

    async with read_session() as db:
        rows = (
            await db.execute(
                select(AlertEvent).order_by(AlertEvent.fired_at.desc()).limit(max(1, min(limit, 200)))
            )
        ).scalars().all()
    return {
        "events": [
            {
                "id": str(event.id),
                "rule": event.rule_name,
                "severity": event.severity,
                "metric": event.metric,
                "value": event.value,
                "threshold": event.threshold,
                "status": event.status,
                "notified": int(event.notified or 0),
                "fired_at": iso_utc(event.fired_at),
            }
            for event in rows
        ]
    }
