from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, is_admin, require_user
from app.core.sanitize import redact_sensitive
from app.core.team_formation import ORCHESTRATOR_ID
from app.core.time_utils import iso_utc
from app.models.agent import Agent
from app.models.group import AgentGroup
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


_GROUP_LEVEL_FIELDS = (
    "status", "consensus", "assignments", "fallback_nodes", "rounds",
    "llm_calls", "joined", "confirmed", "reason",
)


async def _owned_group_ids(user) -> Select:
    """普通用户只能看自己任务的群；管理员看全部（与消息列表同一口径）。"""
    stmt = select(AgentGroup.id)
    if not is_admin(user):
        stmt = stmt.join(Task, Task.id == AgentGroup.task_id).where(Task.owner_id == user.get("id"))
    return stmt


async def _agent_names(db, agent_ids) -> dict[str, tuple[str, str]]:
    ids = [i for i in {a for a in agent_ids if a} if i != "orchestrator-01"]
    if not ids:
        return {}
    rows = (await db.execute(select(Agent).where(Agent.id.in_(ids)))).scalars().all()
    return {a.id: (a.name, str(a.type)) for a in rows}


def _group_view(group: AgentGroup, names: dict[str, tuple[str, str]]) -> dict:
    charter = group.charter or {}
    levels = charter.get("levels") or {}
    ordered = sorted(levels.items(), key=lambda kv: int(kv[0]))
    return {
        "id": group.id,
        "task_id": group.task_id,
        "protocol": charter.get("protocol"),
        "status": group.status,
        "round": group.round,
        "max_rounds": group.max_rounds,
        "llm_calls": group.llm_calls,
        "fallback_levels": group.fallback_levels,
        "levels": [
            {"level": int(key), **{f: value.get(f) for f in _GROUP_LEVEL_FIELDS if f in value}}
            for key, value in ordered
        ],
        "created_at": iso_utc(group.created_at) if group.created_at else None,
        "closed_at": iso_utc(group.closed_at) if group.closed_at else None,
        "members": [
            {
                "agent_id": m.agent_id,
                "agent_name": names.get(m.agent_id, (m.agent_id, ""))[0],
                "agent_type": names.get(m.agent_id, ("", ""))[1],
                "role": m.role,
                "status": m.status,
                "speaks": m.speaks,
                "last_action": m.last_action,
            }
            for m in sorted(group.members, key=lambda m: m.agent_id)
        ],
        # 执行期群内求助记录：谁失败、谁愿意接手、最终由谁接手
        "help": charter.get("help") or [],
    }


@router.get("/groups")
async def list_groups(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """动态成团的群列表（按创建时间倒序）。"""
    user = require_user(request)
    stmt = (
        select(AgentGroup)
        .where(AgentGroup.id.in_(_owned_group_ids(user)))
        .order_by(AgentGroup.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    groups = (await db.execute(stmt)).scalars().all()
    names = await _agent_names(db, [m.agent_id for g in groups for m in g.members])
    return [_group_view(g, names) for g in groups]


@router.get("/groups/{group_id}")
async def get_group(
    group_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """单个群的详情：群公约、成员，以及按时间正序的完整群聊记录。"""
    user = require_user(request)
    stmt = select(AgentGroup).where(
        AgentGroup.id == group_id, AgentGroup.id.in_(_owned_group_ids(user))
    )
    group = (await db.execute(stmt)).scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=404, detail="群不存在或无权查看")
    rows = (
        await db.execute(
            select(Message)
            .where(Message.group_id == group_id)
            .order_by(Message.timestamp.asc(), Message.id.asc())
        )
    ).scalars().all()
    names = await _agent_names(db, [m.sender_id for m in rows] + [m.agent_id for m in group.members])
    messages = []
    for m in rows:
        if m.sender_id == ORCHESTRATOR_ID:
            name, agent_type = "群主", "orchestrator"
        else:
            name, agent_type = names.get(m.sender_id, (m.sender_id, ""))
        messages.append(
            {
                "id": m.id,
                "msg_id": m.msg_id,
                "sender_id": m.sender_id,
                "sender_name": name,
                "sender_type": agent_type,
                "performative": m.performative,
                "content": redact_sensitive(m.content),
                "round": m.round,
                "timestamp": iso_utc(m.timestamp),
            }
        )
    return {**_group_view(group, names), "messages": messages}
