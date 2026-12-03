from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.sanitize import redact_sensitive
from app.core.time_utils import iso_utc
from app.models.message import Message

router = APIRouter(prefix="/messages", tags=["messages"])


@router.get("")
async def list_messages(
    db: AsyncSession = Depends(get_db),
    session_id: str | None = Query(None, description="按 session_id 过滤"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """查询 IoA 通信消息历史。"""
    offset = (page - 1) * page_size
    stmt = select(Message).order_by(Message.timestamp.desc())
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
