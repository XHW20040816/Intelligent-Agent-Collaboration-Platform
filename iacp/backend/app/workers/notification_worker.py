"""Notification Worker：Pro 事件 → 统一 Redis 扇出 → WebSocket。

Flash 的原版事件由执行引擎直接发 Redis；Pro 事件先落 Outbox，经 Kafka/Streams
到这里再转成与 Flash 完全相同的消息 Schema（含 runtime_profile / state_version）。
"""
from __future__ import annotations

import asyncio

from loguru import logger

from app.config import settings
from app.core.redis_client import (
    get_redis,
    publish_subtask_status,
    publish_task_status,
)
from app.pro.bus import consume, default_consumer_id
from app.workers.common import run_worker

_SEEN_PREFIX = "iacp:notify:seen"
_SEEN_TTL = 3600


async def _already_seen(event_id: str) -> bool:
    if not event_id:
        return False
    try:
        r = await get_redis()
        added = await r.set(f"{_SEEN_PREFIX}:{event_id}", "1", ex=_SEEN_TTL, nx=True)
        return not bool(added)
    except Exception:
        return False


async def _handle(envelope: dict) -> None:
    event_id = envelope.get("event_id") or ""
    if await _already_seen(event_id):
        return

    payload = dict(envelope.get("payload") or {})
    if payload.get("runtime_profile") != "pro":
        return

    extra = {
        "event_id": event_id,
        "runtime_profile": "pro",
        "engine_version": payload.get("engine_version"),
        "state_version": int(payload.get("state_version") or 0),
        "trace_id": payload.get("trace_id"),
        "node_id": payload.get("node_id"),
        "agent_type": payload.get("agent_type"),
        "occurred_at": payload.get("occurred_at") or envelope.get("occurred_at"),
    }
    task_id = payload.get("task_id") or envelope.get("aggregate_id")
    status = payload.get("status") or "unknown"
    subtask_id = payload.get("subtask_id")
    if subtask_id:
        await publish_subtask_status(task_id, subtask_id, status, extra=extra)
    else:
        await publish_task_status(task_id, status, extra=extra)


async def _main(stop: asyncio.Event) -> None:
    await consume(
        settings.kafka_topic_task_status,
        settings.kafka_consumer_group,
        default_consumer_id("notification"),
        _handle,
        stop,
    )
    logger.info("[Notification] 消费循环结束")


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    asyncio.run(run_worker("notification-worker", _main))
