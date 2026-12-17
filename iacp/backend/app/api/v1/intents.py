from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    can_access_owned,
    get_db,
    owner_query_filter,
    require_user,
)
from app.core.skill_loader import extract_trigger_tokens
from app.core.submit_limits import check_submit_quota
from app.core.time_utils import iso_utc
from app.models.intent import Intent
from app.models.message import Message
from app.models.project import Project
from app.models.task import SubTask, Task
from app.schemas.intent import IntentCreate
from app.services.intent_service import create_intent

router = APIRouter(prefix="/intents", tags=["intents"])


@router.post("", status_code=201)
async def submit_intent(
    data: IntentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)

    # 幂等：意图解析在请求内同步调 LLM（120s×2 次重试），前端 180s 就超时。
    # 用户刷新再点，过去会再建一个 Intent + Project 并再扣一次 LLM 费用。
    # 幂等键存在数据库（不是 Redis）：单 worker 重启后依然有效。
    idem_key = (request.headers.get("Idempotency-Key") or "").strip()[:128]

    async def _previous() -> Intent | None:
        if not idem_key:
            return None
        row = await db.execute(
            select(Intent).where(
                Intent.owner_id == user["id"],
                Intent.request_key == idem_key,
            )
        )
        return row.scalar_one_or_none()

    previous = await _previous()
    if previous is not None:
        # 幂等重试不消耗额度
        return _to_response(previous)
    await check_submit_quota(user["id"], "intent")

    # 指定已有项目时校验归属，避免把意图挂到别人的项目上
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project or not can_access_owned(project.owner_id, user):
            raise HTTPException(status_code=404, detail="项目不存在")

    try:
        intent = await create_intent(
            db,
            data.user_input,
            owner_id=user["id"],
            project_id=data.project_id,
            new_project_name=data.new_project_name,
            request_key=idem_key or None,
        )
    except IntegrityError as _exc:
        # 并发的两次提交：唯一索引让只有一个请求能插入，另一个回退读它的结果。
        # LLM 只会被调用一次；返回 parsing 中的原意图也符合"不要重复提交"的语义。
        await db.rollback()
        previous = await _previous()
        if previous is not None:
            return _to_response(previous)
        raise HTTPException(status_code=409, detail="提交冲突，请稍后重试") from _exc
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

    # 级联删除关联的任务 & 子任务 & 消息。
    # 关键约束：subtasks.task_id → tasks.id 有外键，删除必须自底向上
    # （先子任务/消息，最后任务），否则触发 ForeignKeyViolation 导致删除永远失败。
    task_ids = [t.id for t in tasks]
    if task_ids:
        await db.execute(delete(SubTask).where(SubTask.task_id.in_(task_ids)))
        # 群与群成员外键指向 tasks / agent_groups：先自底向上清掉，再删任务
        from app.models.group import AgentGroup, GroupMember

        group_ids = select(AgentGroup.id).where(AgentGroup.task_id.in_(task_ids))
        await db.execute(delete(GroupMember).where(GroupMember.group_id.in_(group_ids)))
        await db.execute(delete(AgentGroup).where(AgentGroup.task_id.in_(task_ids)))
        await db.execute(
            delete(Message).where(
                Message.session_id.in_(task_ids + [intent_id])
            )
        )
        # 上面的 running 检查与真正删除之间有竞态窗口：任务可能刚被 worker
        # 认领为 running。用条件 DELETE 兜底，只删仍非 running 的任务；
        # 若 rowcount 不足说明状态刚变化，回滚整笔事务（连子任务删除一起回滚）
        # 并返回 409，避免删掉任务后 worker 继续写入产生孤儿数据。
        deleted = await db.execute(
            delete(Task).where(
                Task.id.in_(task_ids),
                Task.status != "running",
            )
        )
        if deleted.rowcount != len(task_ids):  # pragma: no cover - 并发删除竞态
            await db.rollback()  # pragma: no cover
            raise HTTPException(  # pragma: no cover
                status_code=409,
                detail="意图下有任务刚开始运行，请先取消后再删除",
            )

    await db.delete(intent)
    await db.commit()
    return {"deleted": intent_id}


def _to_response(intent) -> dict:
    return {
        "id": intent.id,
        "user_input": intent.user_input,
        # 需求里写了哪些 @技能名（前端用来显示"本次显式调用的技能"）。
        # 只做语法提取、不查库，列表接口不会因此多出 N 次查询。
        "skill_triggers": [f"@{t}" for t in extract_trigger_tokens(intent.user_input or "")],
        "parsed": intent.parsed,
        "semantic_context": intent.semantic_context,
        "project_id": intent.project_id,
        "status": intent.status,
        "created_at": iso_utc(intent.created_at),
    }
