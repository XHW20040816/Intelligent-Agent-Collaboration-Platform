"""竞速冲突裁决接口：查看与处理竞速合并留下的文件级冲突。

权限要求：agent:manage。
"""
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.models.race_conflict import RaceConflict

router = APIRouter(prefix="/admin/race-conflicts", tags=["race-conflicts"])


@router.get("")
async def list_race_conflicts(
    status: str = "pending",
    # 与其它列表接口同一口径：page≥1、page_size∈[1,200]；裸 int 会让负数/超大值
    # 直接落到 OFFSET/LIMIT，PostgreSQL 报错变 500 或一次拉出整表。
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("agent:manage")),
):
    """列出竞速文件冲突（默认待裁决）。"""
    stmt = select(RaceConflict).order_by(RaceConflict.created_at.desc())
    count_stmt = select(func.count()).select_from(RaceConflict)
    if status and status != "all":
        stmt = stmt.where(RaceConflict.status == status)
        count_stmt = count_stmt.where(RaceConflict.status == status)
    rows = (
        await db.execute(stmt.offset((page - 1) * page_size).limit(page_size))
    ).scalars().all()
    total = int((await db.execute(count_stmt)).scalar() or 0)
    return {
        "total": total,
        "items": [
            {
                "id": r.id,
                "task_id": r.task_id,
                "subtask_id": r.subtask_id,
                "agent_type": r.agent_type,
                "path": r.path,
                "winner_agent_id": r.winner_agent_id,
                "other_agent_id": r.other_agent_id,
                "resolution": r.resolution,
                "status": r.status,
                "detail": r.detail,
            }
            for r in rows
        ]
    }


@router.post("/{conflict_id}/resolve")
async def resolve_race_conflict(
    conflict_id: str,
    data: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("agent:manage")),
):
    """裁决冲突：resolution 取 winner（保留胜出者）或 loser（改用另一候选）。"""
    row = (
        await db.execute(select(RaceConflict).where(RaceConflict.id == conflict_id))
    ).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="冲突记录不存在")
    resolution = str(data.get("resolution") or "winner")
    if resolution not in ("winner", "loser", "manual"):
        raise HTTPException(status_code=400, detail="resolution 必须是 winner/loser/manual")
    row.resolution = resolution
    row.status = "resolved"
    await db.commit()
    return {
        "id": row.id,
        "resolution": row.resolution,
        "status": row.status,
        "resolved_by": user.get("username", ""),
    }
