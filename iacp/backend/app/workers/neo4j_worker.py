"""Neo4j Sync Worker：把 Pro Ontology 变更事件幂等投影到只读图副本。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from loguru import logger

from app.config import settings
from app.pro.bus import consume, default_consumer_id
from app.pro.extensions import sync_ontology_event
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


async def _main(stop: asyncio.Event) -> None:
    if not settings.neo4j_enabled:
        logger.info("[Neo4jSync] NEO4J_ENABLED=false，Worker 空转（主链路不受影响）")
        await stop.wait()
        return
    await consume(
        settings.kafka_topic_ontology_changed,
        settings.kafka_consumer_group,
        default_consumer_id("neo4j-sync"),
        _handle,
        stop,
    )


if __name__ == "__main__":
    asyncio.run(run_worker("neo4j-sync-worker", _main))
