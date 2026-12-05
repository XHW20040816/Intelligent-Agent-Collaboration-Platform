"""Execution Router：任务创建时固定 Flash/Pro 档位，并保证唯一执行器接管。

两种运行模式：
- ``EXECUTION_MODE=embedded``（默认）：Web 进程内执行，保持旧部署与测试行为；
- ``EXECUTION_MODE=external``：Web 只做路由，Flash 走 Redis 队列 + Flash Worker，
  Pro 走 Outbox → Kafka/Redis Streams → Pro Worker（生产与 Compose 使用）。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from loguru import logger

from app.config import settings
from app.core.execution_runner import dispatch_background
from app.core.redis_client import push_flash_task
from app.models.task import Task

RUNTIME_FLASH = "flash"
RUNTIME_PRO = "pro"
ALLOWED_PROFILES = (RUNTIME_FLASH, RUNTIME_PRO)
ENGINE_VERSIONS = {RUNTIME_FLASH: "flash-dag-v1", RUNTIME_PRO: "pro-langgraph-v1"}

_pro_background_tasks: set[asyncio.Task] = set()


class InvalidRuntimeProfile(ValueError):
    pass


def normalize_profile(raw: str | None) -> str:
    """校验并归一化档位；缺省保持旧客户端行为（flash）。"""
    profile = (raw or settings.default_runtime_profile or RUNTIME_FLASH).strip().lower()
    if profile not in ALLOWED_PROFILES:
        raise InvalidRuntimeProfile(f"runtime_profile 只能是 flash 或 pro，收到：{raw!r}")
    return profile


def engine_version_for(profile: str) -> str:
    return ENGINE_VERSIONS[profile]


def is_external_mode() -> bool:
    return (settings.execution_mode or "embedded").lower() == "external"


def new_trace_id() -> str:
    return f"trace_{uuid.uuid4().hex}"


def enqueue_pro_command(
    db,
    task: Task,
    event_type: str = "execution.requested",
    extra: dict | None = None,
) -> None:
    """在调用方事务内写入 Pro 执行命令（Outbox 与业务状态同事务提交）。"""
    from app.pro.outbox import enqueue

    payload = {
        "task_id": task.id,
        "owner_id": task.owner_id,
        "execution_id": task.execution_id,
        "runtime_profile": RUNTIME_PRO,
        "engine_version": task.engine_version or ENGINE_VERSIONS[RUNTIME_PRO],
        "state_version": int(task.state_version or 0),
        # trace_id 任务级固定：同一任务的命令、事件与 Agent 调用共用一条追踪链
        "trace_id": task.trace_id or new_trace_id(),
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        payload.update(extra)
    enqueue(
        db,
        event_id=f"evt_{uuid.uuid4().hex}",
        event_type=event_type,
        aggregate_id=task.id,
        partition_key=task.id,
        payload=payload,
    )


async def dispatch_after_commit(task: Task, preclaimed: bool = True) -> None:
    """提交后的分发动作：embedded 起后台任务；external 入 Flash 队列/Outbox 已写。"""
    if is_external_mode():
        if task.runtime_profile == RUNTIME_FLASH:
            ok = await push_flash_task(task.id)
            if not ok:
                logger.warning(
                    f"[Router] Flash 队列不可用，Worker 将通过 DB 轮询接管任务 {task.id[:8]}"
                )
        else:
            logger.info(f"[Router] Pro 命令已写入 Outbox，任务 {task.id[:8]} 等待 Worker 消费")
        return

    if task.runtime_profile == RUNTIME_FLASH:
        dispatch_background(task.id, preclaimed=preclaimed)
    else:
        dispatch_pro_background(task.id, preclaimed=preclaimed)


def dispatch_pro_background(task_id: str, preclaimed: bool = False) -> asyncio.Task:
    """embedded 模式下的 Pro 后台执行（强引用持有，避免被 GC）。"""
    from app.pro.graph import run_pro_execution

    bg = asyncio.create_task(run_pro_execution(task_id, preclaimed=preclaimed))
    _pro_background_tasks.add(bg)

    def _done(t: asyncio.Task) -> None:
        _pro_background_tasks.discard(t)
        try:
            t.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Router] Pro 后台任务异常（{task_id}）: {exc}", exc_info=True)

    bg.add_done_callback(_done)
    return bg


def reset_task_for_rerun(task: Task, *, keep_completed: bool = True) -> None:
    """续跑/修复前对齐执行元数据；execution_id 不变（同一逻辑执行）。"""
    profile = task.runtime_profile or RUNTIME_FLASH
    task.status = "pending"
    task.engine_version = engine_version_for(profile)
    if profile == RUNTIME_PRO:
        # Flash 的 state_version 由 Redis 单调计数生成；DB 版本抬高会让
        # WebSocket 快照领先于实时事件，导致后续事件被前端丢弃。
        task.state_version = int(task.state_version or 0) + 1
    if not keep_completed:
        task.dispatch_attempts = 0
