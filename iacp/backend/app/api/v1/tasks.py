from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    can_access_owned,
    get_db,
    owner_query_filter,
    require_user,
)
from app.core.time_utils import iso_utc
from app.models.intent import Intent
from app.models.task import Task as TaskModel
from app.schemas.task import TaskCreate
from app.services.task_service import create_task_from_intent, get_task

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.post("", status_code=201)
async def create_task(
    data: TaskCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    user = require_user(request)
    result = await db.execute(select(Intent).where(Intent.id == data.intent_id))
    intent = result.scalar_one_or_none()
    if not intent or not can_access_owned(intent.owner_id, user):
        raise HTTPException(status_code=404, detail="意图不存在")

    # 创建任务幂等：客户端重试（网络抖动/双击）携带同一 Idempotency-Key 时
    # 返回同一任务，避免重复 DAG、重复计费与重复执行。
    from app.pro import idempotency

    idem_key = None
    incoming_hash = None
    if idempotency_key:
        idem_key = f"api:task:{user['id']}:{idempotency_key[:120]}"
        incoming_hash = idempotency.request_hash(data.model_dump())
        existing = await idempotency.get_record(db, idem_key)
        if existing is not None:
            if existing.status == "completed":
                # 同一 Key 必须对应同一请求：参数变了说明客户端复用了 Key，
                # 直接返回旧任务会让调用方以为新请求成功（静默丢任务）。
                if existing.request_hash and existing.request_hash != incoming_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="相同 Idempotency-Key 的请求参数不一致",
                    )
                task_id = (existing.result_ref or {}).get("task_id")
                if task_id:
                    task = await get_task(db, task_id)
                    return _to_task_response(task)
            raise HTTPException(status_code=409, detail="相同 Idempotency-Key 的请求正在处理")

    # 组织在途任务配额：建任务即占用，超额在入口就拒绝，别等执行引擎
    # 跑起来再失败（那时已产生 DAG/子任务/通知）。放在幂等重放之后、
    # begin 之前：同一 Key 的重试要拿回原任务，不能因为原任务占着名额
    # 被判 429；也不能先占幂等锁再被配额拒绝（会留下 processing 死锁）。
    from app.services import organization_service

    try:
        await organization_service.assert_task_capacity(db, intent.owner_id)
    except organization_service.TaskQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    if idem_key:
        _, first = await idempotency.begin(
            db,
            idem_key,
            req_hash=incoming_hash,
            owner_id=user["id"],
        )
        if not first:
            raise HTTPException(status_code=409, detail="相同 Idempotency-Key 的请求正在处理")

    # 任务归属跟随意图，避免管理员代建任务后原用户看不到
    try:
        task = await create_task_from_intent(
            db,
            data.intent_id,
            owner_id=intent.owner_id,
            runtime_profile=data.runtime_profile or "flash",
            team_mode=data.team_mode,
        )
    except ValueError as exc:
        if idem_key:
            await idempotency.fail(db, idem_key, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        # 任何创建失败都要释放幂等记录（否则同 Key 重试永远 409 processing）
        if idem_key:
            await idempotency.fail(db, idem_key, f"{type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail="创建任务失败") from exc

    if idem_key:
        await idempotency.complete(db, idem_key, {"task_id": task.id})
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
                "priority": int(getattr(st, "priority", 3) or 3),
                "acceptance": list(getattr(st, "acceptance", None) or []),
                "input": st.input_data or {},
                "output": st.output_data,
                "started_at": iso_utc(st.started_at),
                "completed_at": iso_utc(st.completed_at),
                "error_message": st.error_message,
            }
            for st in task.subtasks
        ],
        "status": task.status,
        "runtime_profile": getattr(task, "runtime_profile", "flash") or "flash",
        "engine_version": getattr(task, "engine_version", "flash-dag-v1"),
        "execution_id": getattr(task, "execution_id", None),
        "trace_id": getattr(task, "trace_id", None),
        "state_version": int(getattr(task, "state_version", 0) or 0),
        "created_at": iso_utc(task.created_at),
    }
