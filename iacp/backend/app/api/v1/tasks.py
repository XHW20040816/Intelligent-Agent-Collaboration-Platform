from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api.deps import (
    get_db, require_user, can_access_owned, owner_query_filter,
)
from app.schemas.task import TaskCreate
from app.services.task_service import create_task_from_intent, get_task
from app.models.task import Task as TaskModel
from app.models.intent import Intent

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.post("", status_code=201)
async def create_task(data: TaskCreate, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    result = await db.execute(select(Intent).where(Intent.id == data.intent_id))
    intent = result.scalar_one_or_none()
    if not intent or not can_access_owned(intent.owner_id, user):
        raise HTTPException(status_code=404, detail="意图不存在")

    # 任务归属跟随意图，避免管理员代建任务后原用户看不到
    task = await create_task_from_intent(db, data.intent_id, owner_id=intent.owner_id)
    return _to_task_response(task)


@router.get("")
async def list_tasks(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    user = require_user(request)
    offset = (page - 1) * page_size
    stmt = select(TaskModel).order_by(TaskModel.created_at.desc())
    owner_filter = owner_query_filter(TaskModel, user)
    if owner_filter is not None:
        stmt = stmt.where(owner_filter)
    result = await db.execute(stmt.offset(offset).limit(page_size))
    tasks = result.scalars().all()
    return [_to_task_response(t) for t in tasks]


@router.get("/{task_id}")
async def get_task_detail(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    task = await get_task(db, task_id)
    if not can_access_owned(task.owner_id, user):
        raise HTTPException(status_code=404, detail="Task not found")
    return _to_task_response(task)


def _to_task_response(task) -> dict:
    return {
        "id": task.id,
        "intent_id": task.intent_id,
        "dag": task.dag_definition or {"nodes": [], "edges": []},
        "subtasks": [
            {
                "id": st.id,
                "task_id": st.task_id,
                "agent_id": st.agent_id,
                "description": st.description,
                "status": st.status,
                "dependencies": st.dependencies or [],
                "input": st.input_data or {},
                "output": st.output_data,
                "started_at": st.started_at.isoformat() if st.started_at else None,
                "completed_at": st.completed_at.isoformat() if st.completed_at else None,
                "error_message": st.error_message,
            }
            for st in task.subtasks
        ],
        "status": task.status,
        "created_at": task.created_at.isoformat(),
    }
