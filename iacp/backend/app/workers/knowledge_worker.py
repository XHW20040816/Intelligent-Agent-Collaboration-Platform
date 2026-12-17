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
    # 知识事件必须能对应到真实任务，且 owner 一致；否则一条伪造事件就能
    # 把任意文本写进别人的知识库/图投影。
    task_id = str(payload.get("task_id") or "")
    owner_id = str(payload.get("owner_id") or "")
    if task_id:
        from app.db import async_session
        from app.models.task import Task as TaskModel

        async with async_session() as db:
            task = await db.get(TaskModel, task_id)
            if task is None or (owner_id and task.owner_id != owner_id):
                logger.warning(
                    f"[Knowledge] 拒绝无主/归属不符的事件 task={task_id} owner={owner_id}"
                )
                return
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
        return

    # Flash 事件：默认只入证据（半闭环）。开关打开后按"配额"整理——
    # 待整理证据攒到 min_evidence 条才提炼一次，让默认档也能闭合
    # "执行 → 证据 → 知识 → 下次上下文"，同时不让 flash 的成本被每条任务
    # 一次 LLM 提炼打爆。整理走 flash 模型路径（runtime_profile="flash"）。
    if (
        profile != "pro"
        and settings.knowledge_auto_organize_enabled
        and payload.get("owner_id")
    ):
        try:
            from app.core.knowledge_base import organize_pending, pending_evidence_count
            from app.db import async_session

            async with async_session() as db:
                pending = await pending_evidence_count(
                    db,
                    owner_id=payload["owner_id"],
                    window=max(30, settings.knowledge_auto_organize_min_evidence * 2),
                )
                if pending < max(1, settings.knowledge_auto_organize_min_evidence):
                    logger.debug(
                        f"[Knowledge] flash 待整理 {pending} 条，未达配额 "
                        f"{settings.knowledge_auto_organize_min_evidence}，本次跳过提炼"
                    )
                    return
                await organize_pending(
                    db,
                    top_n=settings.knowledge_auto_organize_top_n,
                    owner_id=payload["owner_id"],
                    runtime_profile="flash",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Knowledge] flash 自动整理失败（已隔离）: {exc}")


async def _main(stop: asyncio.Event) -> None:
    await consume(
        settings.kafka_topic_knowledge_requested,
        settings.kafka_consumer_group,
        default_consumer_id("knowledge"),
        _handle,
        stop,
    )


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    asyncio.run(run_worker("knowledge-worker", _main))
