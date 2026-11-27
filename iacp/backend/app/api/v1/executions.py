import asyncio
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from loguru import logger
from app.api.deps import get_db, require_user, can_access_owned
from app.config import settings
from app.core.execution_engine import execute_task, _fail_task
from app.core.redis_client import signal_cancel
from app.models.task import Task as TaskModel, SubTask
from app.models.message import Message

router = APIRouter(prefix="/executions", tags=["executions"])


async def _run_execution_with_timeout(task_id: str) -> None:
    """带超时看门狗的后台执行入口。"""
    try:
        await asyncio.wait_for(execute_task(task_id), timeout=settings.task_timeout)
    except asyncio.TimeoutError:
        logger.error(f"[Execution] 任务 {task_id} 执行超时（>{settings.task_timeout}s），标记 failed")
        await _fail_task(task_id, f"execution timeout after {settings.task_timeout}s")


@router.post("/{task_id}/start")
async def start_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not can_access_owned(task.owner_id, user):
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Task status is {task.status}, cannot start",
        )

    bg_task = asyncio.create_task(_run_execution_with_timeout(task_id))

    def _on_done(t: asyncio.Task):
        try:
            t.result()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Execution] 后台任务异常 (task_id={task_id}): {e}", exc_info=True)

    bg_task.add_done_callback(_on_done)
    return {"task_id": task_id, "status": "started"}


@router.post("/{task_id}/cancel")
async def cancel_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    # 1. 检查任务是否存在且状态允许取消
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not can_access_owned(task.owner_id, user):
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail=f"Task status is {task.status}, cannot cancel")

    # 2. 在 Redis 中写入取消信号（执行引擎轮询检测）
    await signal_cancel(task_id)

    # 3. 收集将被取消的子任务（先收集 ID，避免 scalar 被消费后无法复用）
    subtasks_pending = await db.execute(
        select(SubTask).where(
            SubTask.task_id == task_id,
            SubTask.status.in_(["pending", "waiting"]),
        )
    )
    subtasks_running = await db.execute(
        select(SubTask).where(
            SubTask.task_id == task_id,
            SubTask.status.in_(["running", "healing", "verifying"]),
        )
    )
    pending_list = subtasks_pending.scalars().all()
    running_list = subtasks_running.scalars().all()
    cancelled_ids = [st.id for st in pending_list + running_list]

    # 4. 批量标记为 cancelled
    for st in pending_list + running_list:
        st.status = "cancelled"

    # 5. task 状态直接标记为 cancelled
    task.status = "cancelled"

    await db.commit()

    # 6. 记录 CANCEL 消息（独立事务，SQLite 锁冲突时降级跳过）
    try:
        db.add(Message(
            id=str(uuid.uuid4()),
            msg_id=str(uuid.uuid4()),
            session_id=task_id,
            sender_id="orchestrator",
            receiver_id="*",
            performative="CANCEL",
            content={
                "action": "cancel_execution",
                "task_id": task_id,
                "cancelled_subtasks": cancelled_ids,
                "reason": "用户主动取消",
            },
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        await db.commit()
    except Exception as e:
        logger.warning(f"记录 CANCEL 消息失败（不影响取消操作）: {e}")
        await db.rollback()

    return {"task_id": task_id, "status": "cancelled"}
