from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, is_admin, require_user
from app.core.sanitize import redact_sensitive
from app.core.time_utils import iso_utc
from app.models.message import Message
from app.models.task import Task

router = APIRouter(prefix="/messages", tags=["messages"])


@router.get("")
async def list_messages(
    request: Request,
    db: AsyncSession = Depends(get_db),
    session_id: str | None = Query(None, description="按 session_id 过滤"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """查询 IoA 通信消息历史。

    session_id 就是 task id。普通用户只能看自己任务的对话；管理员看全部。
    此前只靠 message:read 权限点，普通用户 403 而管理员可翻看所有人的对话，
    既越权又功能不一致。
    """
    user = require_user(request)
    offset = (page - 1) * page_size
    stmt = select(Message).order_by(Message.timestamp.desc())
    if not is_admin(user):
        # 用属于当前用户的 task id 做白名单过滤，避免跨用户消息泄露。
        owned_ids = select(Task.id).where(Task.owner_id == user.get("id"))
        stmt = stmt.where(Message.session_id.in_(owned_ids))
    if session_id:
        stmt = stmt.where(Message.session_id == session_id)
    stmt = stmt.offset(offset).limit(page_size)
    result = await db.execute(stmt)
    messages = result.scalars().all()
    return [
        {
            "id": m.id,
            "msg_id": m.msg_id,
            "session_id": m.session_id,
            "sender_id": m.sender_id,
            "receiver_id": m.receiver_id,
            "performative": m.performative,
            "content": redact_sensitive(m.content),
            "in_reply_to": m.in_reply_to,
            "timestamp": iso_utc(m.timestamp),
        }
        for m in messages
    ]
