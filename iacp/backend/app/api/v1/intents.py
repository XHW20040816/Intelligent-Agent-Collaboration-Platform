from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select
from app.api.deps import (
    get_db, require_user, can_access_owned, owner_query_filter,
)
from app.schemas.intent import IntentCreate
from app.services.intent_service import create_intent
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import Task, SubTask
from app.models.message import Message

router = APIRouter(prefix="/intents", tags=["intents"])


@router.post("", status_code=201)
async def submit_intent(
    data: IntentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)

    # 指定已有项目时校验归属，避免把意图挂到别人的项目上
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project or not can_access_owned(project.owner_id, user):
            raise HTTPException(status_code=404, detail="项目不存在")

    intent = await create_intent(
        db,
        data.user_input,
        owner_id=user["id"],
        project_id=data.project_id,
        new_project_name=data.new_project_name,
    )
    return _to_response(intent)


@router.get("")
async def list_intents(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    user = require_user(request)
    offset = (page - 1) * page_size
    stmt = select(Intent).order_by(Intent.created_at.desc())
    owner_filter = owner_query_filter(Intent, user)
    if owner_filter is not None:
        stmt = stmt.where(owner_filter)
    result = await db.execute(stmt.offset(offset).limit(page_size))
    intents = result.scalars().all()
    return [_to_response(i) for i in intents]


@router.get("/{intent_id}")
async def get_intent(intent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    result = await db.execute(select(Intent).where(Intent.id == intent_id))
    intent = result.scalar_one_or_none()
    if not intent or not can_access_owned(intent.owner_id, user):
        raise HTTPException(status_code=404, detail="Intent not found")
    return _to_response(intent)


@router.delete("/{intent_id}")
async def delete_intent(intent_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """删除意图及其关联的任务、子任务和消息记录。"""
    user = require_user(request)
    result = await db.execute(select(Intent).where(Intent.id == intent_id))
    intent = result.scalar_one_or_none()
    if not intent or not can_access_owned(intent.owner_id, user):
        raise HTTPException(status_code=404, detail="Intent not found")

    # 运行中的任务仍被执行引擎持有，直接删除会产生孤儿写入，先要求取消
    task_result = await db.execute(select(Task).where(Task.intent_id == intent_id))
    tasks = task_result.scalars().all()
    running = [t.id for t in tasks if t.status == "running"]
    if running:
        raise HTTPException(
            status_code=409,
            detail=f"意图下存在运行中的任务（{', '.join(running)}），请先取消后再删除",
        )

    # 级联删除关联的任务 & 子任务 & 消息
    task_ids = [t.id for t in tasks]
    if task_ids:
        await db.execute(delete(SubTask).where(SubTask.task_id.in_(task_ids)))
        await db.execute(
            delete(Message).where(
                Message.session_id.in_(task_ids + [intent_id])
            )
        )
        await db.execute(delete(Task).where(Task.id.in_(task_ids)))

    await db.delete(intent)
    await db.commit()
    return {"deleted": intent_id}


def _to_response(intent) -> dict:
    return {
        "id": intent.id,
        "user_input": intent.user_input,
        "parsed": intent.parsed,
        "semantic_context": intent.semantic_context,
        "project_id": intent.project_id,
        "status": intent.status,
        "created_at": intent.created_at.isoformat(),
    }
