"""Pro Outbox：与业务状态同事务写入，由 Relay 异步发布到事件总线。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.pro import OutboxEvent
from app.pro.bus import EventBusUnavailable, publish

TOPIC_BY_EVENT = {
    "execution.requested": "iacp.execution.requested",
    "execution.cancel_requested": "iacp.execution.cancel_requested",
    "task.status_changed": "iacp.task.status_changed",
    "subtask.status_changed": "iacp.task.status_changed",
    "audit.recorded": "iacp.audit.recorded",
    "knowledge.organize_requested": "iacp.knowledge.organize_requested",
    "ontology.changed": "iacp.ontology.changed",
}


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def enqueue(
    db: AsyncSession,
    *,
    event_id: str,
    event_type: str,
    aggregate_id: str,
    partition_key: str,
    payload: dict,
    aggregate_type: str = "task",
    event_version: int = 1,
) -> OutboxEvent:
    """向当前事务追加一条待发布事件（调用方负责 commit）。"""
    row = OutboxEvent(
        event_id=event_id,
        event_type=event_type,
        event_version=event_version,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        partition_key=partition_key or aggregate_id,
        payload=payload,
        status="pending",
        retry_count=0,
        available_at=_utcnow_naive(),
    )
    db.add(row)
    return row


def _envelope(row: OutboxEvent) -> dict:
    payload = dict(row.payload or {})
    envelope = {
        "event_id": row.event_id,
        "event_type": row.event_type,
        "event_version": row.event_version,
        "aggregate_type": row.aggregate_type,
        "aggregate_id": row.aggregate_id,
        "partition_key": row.partition_key,
        "occurred_at": (row.created_at or _utcnow_naive()).isoformat(),
        "payload": payload,
    }
    # 方案 7.3 事件信封：task_id/execution_id/runtime_profile/state_version/trace_id
    # 必须在信封顶层（payload 内保留原值以兼容既有消费者）
    for key in ("task_id", "execution_id", "runtime_profile", "state_version", "trace_id"):
        if key in payload:
            envelope[key] = payload[key]
    return envelope


async def relay_once(db: AsyncSession, limit: int | None = None) -> int:
    """发布一批待发送事件；返回成功条数。

    分三段，避免在持锁事务里做网络调用：
    1. 短事务认领批次（行锁 + 把 available_at 推后一个租约）；
    2. 事务外发布到 Kafka/Redis；
    3. 独立短事务回写 published / failed / pending+backoff。
    发布成功但回写失败时最多重复投递一次，消费端按 event_id 去重。
    """
    limit = limit or settings.outbox_relay_batch
    now = _utcnow_naive()
    lease_until = now + timedelta(seconds=max(1, settings.outbox_lease_seconds))
    stmt = (
        select(OutboxEvent)
        .where(OutboxEvent.status == "pending")
        .where((OutboxEvent.available_at.is_(None)) | (OutboxEvent.available_at <= now))
        .order_by(OutboxEvent.created_at.asc())
        .limit(limit)
    )
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)

    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        return 0

    # commit 后 ORM 属性会过期（异步下访问会抛 MissingGreenlet），先取出所需字段
    batch = [
        {
            "event_id": row.event_id,
            "event_type": row.event_type,
            "partition_key": row.partition_key,
            "envelope": _envelope(row),
            "retry_count": int(row.retry_count or 0),
        }
        for row in rows
    ]
    await db.execute(
        update(OutboxEvent)
        .where(OutboxEvent.event_id.in_([b["event_id"] for b in batch]))
        .values(available_at=lease_until)
        .execution_options(synchronize_session=False)
    )
    await db.commit()

    published = 0
    for item in batch:
        topic = TOPIC_BY_EVENT.get(item["event_type"])
        if topic is None:
            item["result"] = "unknown"
            continue
        try:
            await publish(topic, item["partition_key"], item["envelope"])
        except EventBusUnavailable as exc:
            item["result"] = "retry"
            item["error"] = str(exc)[:500]
        else:
            item["result"] = "ok"
            published += 1

    for item in batch:
        stmt_update = (
            update(OutboxEvent)
            .where(OutboxEvent.event_id == item["event_id"])
            .execution_options(synchronize_session=False)
        )
        if item["result"] == "ok":
            await db.execute(
                stmt_update.values(status="published", published_at=now, last_error=None)
            )
        elif item["result"] == "unknown":
            await db.execute(
                stmt_update.values(
                    status="failed",
                    last_error=f"unknown event_type: {item['event_type']}",
                )
            )
        else:
            retry = item["retry_count"] + 1
            if retry >= settings.outbox_max_retries:
                await db.execute(
                    stmt_update.values(
                        status="failed", retry_count=retry, last_error=item.get("error", "")
                    )
                )
            else:
                backoff = min(60, 2 ** retry)
                await db.execute(
                    stmt_update.values(
                        status="pending",
                        retry_count=retry,
                        last_error=item.get("error", ""),
                        available_at=now + timedelta(seconds=backoff),
                    )
                )
            logger.warning(
                f"[Outbox] 事件 {item['event_type']}/{item['event_id'][:12]} 发布失败"
                f"（第 {retry} 次）: {item.get('error', '')}"
            )
    await db.commit()
    return published


async def relay_loop(stop: asyncio.Event) -> None:
    from app.db import async_session

    logger.info("[Outbox] Relay 已启动")
    while not stop.is_set():
        try:
            async with async_session() as db:
                await relay_once(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Outbox] Relay 循环异常: {exc}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.outbox_relay_interval_seconds)
        except asyncio.TimeoutError:
            pass
    logger.info("[Outbox] Relay 已停止")
