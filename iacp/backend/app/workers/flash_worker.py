"""Flash Worker：独立消费 runtime_profile=flash 的任务，运行原版自研 DAG。

队列（Redis List）负责低延迟分发；DB 轮询负责崩溃/队列丢失后的兜底。
两条路径都进入 ``execution_runner.run_execution_with_timeout``，执行锁保证
同一任务不会被多个 Worker 同时推进。
"""
from __future__ import annotations

import asyncio

from loguru import logger
from sqlalchemy import select

from app.config import settings
from app.core.execution_runner import run_execution_with_timeout
from app.core.redis_client import pop_flash_task, task_heartbeat_alive
from app.models.task import Task as TaskModel
from app.workers.common import run_worker


async def _claim_from_db() -> str | None:
    """DB 兜底：找已认领但无执行心跳的 Flash 任务。"""
    from app.db import async_session

    try:
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(TaskModel)
                    .where(
                        TaskModel.runtime_profile == "flash",
                        TaskModel.status == "running",
                    )
                    .order_by(TaskModel.created_at.asc())
                    .limit(10)
                )
            ).scalars().all()
            candidate_ids = [t.id for t in rows]
        for task_id in candidate_ids:
            alive = await task_heartbeat_alive(task_id)
            if alive is False:
                logger.warning(f"[FlashWorker] DB 兜底接管任务 {task_id[:8]}")
                return task_id
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[FlashWorker] DB 轮询失败: {exc}")
    return None


async def _main(stop: asyncio.Event) -> None:
    while not stop.is_set():
        task_id = await pop_flash_task(timeout=settings.flash_worker_poll_seconds)
        if not task_id:
            task_id = await _claim_from_db()
        if not task_id:
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.flash_worker_poll_seconds)
            except asyncio.TimeoutError:
                pass
            continue
        try:
            await run_execution_with_timeout(task_id, preclaimed=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[FlashWorker] 任务 {task_id[:8]} 执行异常: {exc}")


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    asyncio.run(run_worker("flash-worker", _main))
