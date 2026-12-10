"""Pro Worker：消费执行命令，调用 LangGraph 编排（支持 Checkpoint 恢复）。

命令来源：
- Kafka（生产）或 Redis Streams（本地 fallback），主题固定
  ``iacp.execution.requested`` / ``iacp.execution.cancel_requested``；
- 消费前校验 ``runtime_profile=pro``，Flash 任务一律拒绝。
"""
from __future__ import annotations

import asyncio

from loguru import logger
from sqlalchemy import select, update

from app.config import settings
from app.core.redis_client import signal_cancel
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.pro.bus import consume, default_consumer_id
from app.pro.graph import run_pro_execution
from app.workers.common import run_worker


def _task_id(envelope: dict) -> str | None:
    payload = envelope.get("payload") or {}
    return payload.get("task_id") or envelope.get("aggregate_id")


async def _handle_requested(envelope: dict) -> None:
    payload = envelope.get("payload") or {}
    if payload.get("runtime_profile") not in (None, "pro"):
        logger.warning(f"[ProWorker] 拒绝非 Pro 执行命令: {payload.get('runtime_profile')}")
        return
    task_id = _task_id(envelope)
    if not task_id:
        return

    from app.db import async_session

    async with async_session() as db:
        task = (
            await db.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one_or_none()
        if task is None:
            logger.warning(f"[ProWorker] 任务不存在: {task_id}")
            return
        if task.runtime_profile != "pro":
            logger.error(f"[ProWorker] 跨档命令已拒绝: {task_id} profile={task.runtime_profile}")
            return
        # 信封里的 owner/execution/state 必须与数据库一致：伪造一条总线事件
        # 不能把别人的 pending 任务拉起来，也不能用旧 execution 重放新任务。
        payload_owner = payload.get("owner_id")
        if payload_owner and payload_owner != task.owner_id:
            logger.error(f"[ProWorker] 事件 owner 与任务归属不一致，拒绝: {task_id}")
            return
        payload_exec = payload.get("execution_id")
        if payload_exec and task.execution_id and payload_exec != task.execution_id:
            logger.warning(f"[ProWorker] 过期 execution 命令，跳过: {task_id}")
            return
        payload_state = payload.get("state_version")
        if payload_state is not None and int(payload_state) < int(task.state_version or 0):
            logger.warning(f"[ProWorker] 过期 state_version 命令，跳过: {task_id}")
            return
        if task.status not in ("pending", "running"):
            logger.info(f"[ProWorker] 任务 {task_id[:8]} 状态 {task.status}，跳过命令")
            return

    await run_pro_execution(task_id, preclaimed=True)


async def _handle_cancel(envelope: dict) -> None:
    payload = envelope.get("payload") or {}
    if payload.get("runtime_profile") not in (None, "pro"):
        logger.warning("[ProWorker] 拒绝非 Pro 取消命令")
        return
    task_id = _task_id(envelope)
    if not task_id:
        return

    from app.db import async_session

    async with async_session() as db:
        task = await db.get(TaskModel, task_id)
        if task is None or task.runtime_profile != "pro":
            return
        payload_owner = payload.get("owner_id")
        if payload_owner and payload_owner != task.owner_id:
            logger.error(f"[ProWorker] 取消事件 owner 与任务归属不一致，拒绝: {task_id}")
            return
        if task.status not in ("pending", "running"):
            return
        # 校验通过后才写取消信号，避免伪造事件先污染 Redis 再被拒绝。
        await signal_cancel(task_id)
        await db.execute(
            update(SubTask)
            .where(SubTask.task_id == task_id)
            .where(SubTask.status.in_(("pending", "waiting", "running", "healing", "verifying")))
            .values(status="cancelled")
        )
        task.status = "cancelled"
        await db.commit()
        logger.warning(f"[ProWorker] 任务 {task_id[:8]} 已持久化取消")


async def _main(stop: asyncio.Event) -> None:
    consumer_id = default_consumer_id("pro-worker")
    topics = (
        settings.kafka_topic_execution_requested,
        settings.kafka_topic_execution_cancel,
    )
    failures: list[BaseException] = []

    def _on_done(task: asyncio.Task) -> None:
        """订阅协程不该自己结束：结束后要留下痕迹，并让进程重启。

        ``consume()`` 内部已经对连接类异常做了无限退避重连，能走到这里的基本
        只有代码缺陷。原来的实现把 task 创建后就不再管，协程静默死掉时进程
        仍然 Running、心跳照写 —— Job 看起来健康，队列却不再前进。
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(f"[ProWorker] 订阅协程异常退出，将以非 0 码退出交由 k8s 重启: {exc}")
        failures.append(exc)
        stop.set()

    tasks = [
        asyncio.create_task(
            consume(topic, settings.kafka_consumer_group, consumer_id, handler, stop)
        )
        for topic, handler in zip(topics, (_handle_requested, _handle_cancel), strict=True)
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
    asyncio.run(run_worker("pro-worker", _main))
