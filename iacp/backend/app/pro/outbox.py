"""Pro Outbox：与业务状态同事务写入，由 Relay 异步发布到事件总线。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import select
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
    return {
        "event_id": row.event_id,
        "event_type": row.event_type,
        "event_version": row.event_version,
        "aggregate_type": row.aggregate_type,
        "aggregate_id": row.aggregate_id,
        "partition_key": row.partition_key,
        "occurred_at": (row.created_at or _utcnow_naive()).isoformat(),
        "payload": payload,
    }


async def relay_once(db: AsyncSession, limit: int | None = None) -> int:
    """发布一批待发送事件；返回成功条数。失败保留 pending 并累加重试。"""
    limit = limit or settings.outbox_relay_batch
    now = _utcnow_naive()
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
    published = 0
    for row in rows:
        topic = TOPIC_BY_EVENT.get(row.event_type)
        if topic is None:
            row.status = "failed"
            row.last_error = f"unknown event_type: {row.event_type}"
            continue
        try:
            await publish(topic, row.partition_key, _envelope(row))
        except EventBusUnavailable as exc:
            row.retry_count = int(row.retry_count or 0) + 1
            row.last_error = str(exc)[:500]
            if row.retry_count >= settings.outbox_max_retries:
                row.status = "failed"
            else:
                backoff = min(60, 2 ** row.retry_count)
                row.available_at = now + timedelta(seconds=backoff)
            logger.warning(
                f"[Outbox] 事件 {row.event_type}/{row.event_id[:12]} 发布失败"
                f"（第 {row.retry_count} 次）: {exc}"
            )
        else:
            row.status = "published"
            row.published_at = now
            published += 1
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
