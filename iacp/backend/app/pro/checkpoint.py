"""Pro Checkpoint：每个 execution_id 的最新有效图状态。"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pro import ProCheckpoint


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
        row.state_version = state_version
        row.graph_state = state
        row.engine_version = engine_version
        row.updated_at = _utcnow_naive()
    await db.commit()
    return row
