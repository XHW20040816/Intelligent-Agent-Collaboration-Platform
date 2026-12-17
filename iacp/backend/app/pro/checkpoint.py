"""Pro Checkpoint：每个 execution_id 的最新有效图状态。"""
from __future__ import annotations

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.pro import ProCheckpoint


async def load(db: AsyncSession, execution_id: str) -> dict | None:
    row = (
        await db.execute(
            select(ProCheckpoint).where(ProCheckpoint.execution_id == execution_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    state = dict(row.graph_state or {})
    state["state_version"] = row.state_version
    return state


async def save(
    db: AsyncSession,
    *,
    execution_id: str,
    task_id: str,
    state_version: int,
    state: dict,
    engine_version: str = "pro-langgraph-v1",
) -> ProCheckpoint:
    """写入该 execution 的最新图状态；版本只允许前进，不允许回退。

    同一 execution 内所有节点用 task.state_version 写快照，续跑时 task 侧 +1，
    所以「版本单调」等价于「一次执行的状态只前进」。没有这层守卫时，崩溃前
    那次执行若还有迟到的回写（进程没死透、异步任务收尾晚于看门狗重投），
    它会把续跑已经推进的 graph_state 覆盖回旧快照——恢复出来的 current_node
    是上一步，于是同一个节点被重跑一遍，正是"续跑不重跑"要防的事。

    相同版本允许覆盖：一次执行内多个节点共用一个 state_version，靠后写入的
    图状态才是更新的那一份。
    """
    row = (
        await db.execute(
            select(ProCheckpoint).where(ProCheckpoint.execution_id == execution_id)
        )
    ).scalar_one_or_none()
    if row is None:
        row = ProCheckpoint(
            execution_id=execution_id,
            task_id=task_id,
            state_version=state_version,
            graph_state=state,
            engine_version=engine_version,
        )
        db.add(row)
    else:
        incoming = int(state_version or 0)
        current = int(row.state_version or 0)
        if incoming < current:
            # 陈旧写入（崩溃前的迟到回写）：保留已前进的快照
            logger.warning(
                f"[Checkpoint] 拒绝版本回退 exec={execution_id[:12]} "
                f"{incoming} < {current}，保留现有快照"
            )
            return row
        row.state_version = state_version
        row.graph_state = state
        row.engine_version = engine_version
        row.updated_at = utcnow()
    await db.commit()
    return row
