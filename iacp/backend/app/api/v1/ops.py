"""可观测性指标端点（实施方案 12.1）。

只读聚合查询，管理员专用；返回分档任务成功率、Outbox 发布延迟、
幂等记录规模与跨档隔离检查结果。不引入外部 metrics 依赖，
Compose/K8s 抓取由后续接入 Prometheus exporter 承担。
"""
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from app.api.deps import require_user
from app.core.observability import swallowed_counts
from app.core.time_utils import iso_utc
from app.db import async_session

router = APIRouter(prefix="/ops", tags=["ops"])

_TERMINAL = ("completed", "failed", "cancelled")


@router.get("/metrics")
async def ops_metrics(request: Request):
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可查看运行指标")

    from app.models.pro import IdempotencyRecord, OutboxEvent
    from app.models.task import Task as TaskModel

    async with async_session() as db:
        # 分档任务数与成功率（禁止只看汇总平均）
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
        for profile, bucket in by_profile.items():
            done = sum(
                bucket["by_status"].get(s, 0) for s in ("completed", "failed")
            )
            bucket["success_rate"] = (
                round(bucket["by_status"].get("completed", 0) / done, 4) if done else 0.0
            )

        # Outbox 状态与发布延迟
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
        )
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

        # 跨档隔离检查：非 Pro 任务出现在 Pro 事件流（partition_key=task_id）
        # 意味着路由隔离失效，方案 12.1 要求该值恒为零。
        cross_profile_rows = (
            await db.execute(
                select(func.count(func.distinct(OutboxEvent.aggregate_id)))
                .select_from(OutboxEvent)
                .join(TaskModel, TaskModel.id == OutboxEvent.aggregate_id)
                .where(TaskModel.runtime_profile != "pro")
            )
        ).scalar() or 0

    neo4j_last_sync = None
    try:
        from app.core.redis_client import get_redis
        from app.workers.neo4j_worker import NEO4J_LAST_SYNC_KEY

        redis = await get_redis()
        raw = await redis.get(NEO4J_LAST_SYNC_KEY)
        if raw:
            text = raw.decode() if isinstance(raw, bytes) else str(raw)
            last = datetime.fromisoformat(text)
            if last.tzinfo is not None:
                last = last.astimezone(timezone.utc).replace(tzinfo=None)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            neo4j_last_sync = {
                "at": text,
                "lag_seconds": round((now - last).total_seconds(), 1),
            }
    except Exception:  # noqa: BLE001 - Redis 不可用时指标缺省
        neo4j_last_sync = None

    return {
        "generated_at": iso_utc(datetime.now(timezone.utc)),
        "tasks_by_profile": by_profile,
        "outbox": {"by_status": outbox, "publish_latency": outbox_latency},
        "idempotency_records": int(idempotent_total),
        "cross_profile_violations": int(cross_profile_rows),
        "neo4j_sync": neo4j_last_sync,
        "swallowed_exceptions": swallowed_counts(),
    }
