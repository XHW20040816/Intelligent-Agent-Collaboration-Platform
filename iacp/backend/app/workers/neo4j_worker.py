"""Neo4j Sync Worker：把知识/本体与任务生命周期事件幂等投影到派生图。

两个订阅：
- `ontology.changed` → Concept / KnowledgeArticle / Evidence 知识图；
- `task.status_changed` → Task / SubTask / Agent / File 执行图。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from loguru import logger

from app.config import settings
from app.pro.bus import consume, default_consumer_id
from app.pro.extensions import sync_ontology_event, sync_task_event
from app.workers.common import run_worker

# 同步延迟监控（方案 11.5）：最近一次成功同步的时间戳，供指标端点读取
NEO4J_LAST_SYNC_KEY = "pro:neo4j:last_sync_at"


async def _handle(envelope: dict) -> None:
    result = await sync_ontology_event(envelope.get("payload") or {})
    if result.get("status") not in ("ok", "skipped"):
        logger.warning(f"[Neo4jSync] 同步未完成: {result}")
        return
    if result.get("status") == "ok":
        try:
            from app.core.redis_client import get_redis

            await get_redis().set(
                NEO4J_LAST_SYNC_KEY,
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception as exc:  # noqa: BLE001 - 监控数据不阻断同步
            logger.debug(f"[Neo4jSync] 记录同步时间失败: {exc}")


async def _handle_task(envelope: dict) -> None:
    """任务/子任务生命周期事件 → 执行图（Task/SubTask/Agent/File）。

    这是 task.status_changed 的第二个消费者组：通知 Worker 负责实时推送，
    这里负责把执行血缘落到 Neo4j。两边互不影响，图服务故障只丢投影。
    """
    payload = envelope.get("payload") or {}
    if payload.get("runtime_profile") not in (None, "pro"):
        return
    result = await sync_task_event(payload)
    if result.get("status") not in ("ok", "skipped"):
        logger.warning(f"[Neo4jSync] 任务图投影未完成: {result}")


async def _main(stop: asyncio.Event) -> None:
    if not settings.neo4j_enabled:
        logger.info("[Neo4jSync] NEO4J_ENABLED=false，Worker 空转（主链路不受影响）")
        await stop.wait()
        return

    consumer_id = default_consumer_id("neo4j-sync")
    subscriptions = (
        (settings.kafka_topic_ontology_changed, _handle),
        (settings.kafka_topic_task_status, _handle_task),
    )
    failures: list[BaseException] = []

    def _on_done(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(f"[Neo4jSync] 订阅协程异常退出，将由进程退出触发重启: {exc}")
        failures.append(exc)
        stop.set()

    tasks = [
        asyncio.create_task(
            consume(topic, settings.kafka_consumer_group, consumer_id, handler, stop)
        )
        for topic, handler in subscriptions
    ]
    for task in tasks:
        task.add_done_callback(_on_done)

    await stop.wait()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if failures:
        raise RuntimeError(f"订阅协程异常退出：{failures[0]!r}")


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    asyncio.run(run_worker("neo4j-sync-worker", _main))
