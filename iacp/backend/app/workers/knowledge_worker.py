"""Knowledge Worker：异步知识整理（RAG 证据入库），不阻塞任务推进。"""
from __future__ import annotations

import asyncio

from loguru import logger

from app.config import settings
from app.core.knowledge_base import ingest_evidence
from app.pro.bus import consume, default_consumer_id
from app.workers.common import run_worker


async def _handle(envelope: dict) -> None:
    payload = envelope.get("payload") or {}
    profile = (payload.get("runtime_profile") or "flash").lower()
    try:
        await asyncio.wait_for(
            ingest_evidence(
                agent_type=payload.get("agent_type", "code_agent"),
                description=payload.get("description", ""),
                output=payload.get("output") or {},
                task_id=payload.get("task_id", ""),
                owner_id=payload.get("owner_id", ""),
                node_id=payload.get("node_id", ""),
            ),
            timeout=float(payload.get("timeout_seconds") or 120),
        )
    except asyncio.TimeoutError:
        logger.warning("[Knowledge] 证据入库超时，已跳过")
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Knowledge] 证据入库失败: {exc}")
        return

    # Pro 事件：证据入库后触发 LLMWiki/Ontology 整理，模型调用经 LangChain
    # 适配层（方案 7.2 / 7.3）。整理失败只记日志，不阻断 Worker 消费。
    if profile == "pro" and payload.get("owner_id"):
        try:
            from app.core.knowledge_base import organize_pending
            from app.db import async_session

            async with async_session() as db:
                await organize_pending(
                    db, owner_id=payload["owner_id"], runtime_profile="pro"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Knowledge] Pro 知识整理失败（已隔离）: {exc}")


async def _main(stop: asyncio.Event) -> None:
    await consume(
        settings.kafka_topic_knowledge_requested,
        settings.kafka_consumer_group,
        default_consumer_id("knowledge"),
        _handle,
        stop,
    )


if __name__ == "__main__":
    asyncio.run(run_worker("knowledge-worker", _main))
