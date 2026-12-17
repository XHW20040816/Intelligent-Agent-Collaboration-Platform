"""`group_negotiation` 的 session 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
from loguru import logger
from sqlalchemy import func, select

from app.config import settings
from app.core.ioa_protocol import Performative, create_envelope
from app.core.sanitize import redact_sensitive
from app.core.team_formation import (
    BROADCAST,
    ORCHESTRATOR_ID,
)
from app.models.group import AgentGroup, GroupMember, new_group_id
from app.models.message import Message
from app.models.task import SubTask

from . import protocol, types


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _agent_type_of(subtask: SubTask) -> str:
    return str((subtask.input_data or {}).get("agent_type") or "")


def _node_cards(subtasks: list[SubTask], names: dict[str, str]) -> list[dict]:
    cards = []
    for st in subtasks:
        data = st.input_data or {}
        cards.append(
            {
                "node_id": st.node_id,
                "description": st.description or "",
                "requested_type": _agent_type_of(st),
                "acceptance": list(data.get("acceptance") or []),
                "files": list(data.get("files") or []),
                "current_assignee": names.get(st.agent_id or "", st.agent_id or ""),
            }
        )
    return cards


def _add_message(
    db,
    task_id: str,
    group_id: str,
    round_no: int,
    sender_id: str,
    performative: Performative,
    content: dict,
) -> None:
    envelope = create_envelope(
        sender_id=sender_id,
        receiver_id=BROADCAST,
        session_id=task_id,
        performative=performative,
        content=content,
        group_id=group_id,
        round_no=round_no,
    )
    db.add(
        Message(
            msg_id=envelope["msg_id"],
            session_id=task_id,
            sender_id=sender_id,
            receiver_id=BROADCAST,
            performative=envelope["performative"],
            content=redact_sensitive(envelope["content"]),
            group_id=group_id,
            round=round_no,
            timestamp=_utcnow(),
        )
    )


async def ensure_group(db, task, agents: list) -> AgentGroup:
    """取出或创建任务对应的群，并把成员登记为受邀状态。"""
    group_id = new_group_id(task.id)
    group = (await db.execute(select(AgentGroup).where(AgentGroup.id == group_id))).scalar_one_or_none()
    if group is None:
        group = AgentGroup(
            id=group_id,
            task_id=task.id,
            initiator_id=ORCHESTRATOR_ID,
            status="forming",
            round=0,
            max_rounds=max(1, int(settings.team_group_max_rounds)),
            charter={"protocol": protocol.PROTOCOL, "levels": {}},
            llm_calls=0,
            fallback_levels=0,
        )
        db.add(group)
        await db.flush()
    # 显式查询而不是读 group.members：新建对象的关联集合尚未加载，
    # 异步会话下惰性加载会抛 MissingGreenlet。
    known = {
        m.agent_id
        for m in (
            await db.execute(select(GroupMember).where(GroupMember.group_id == group_id))
        ).scalars().all()
    }
    for agent in agents:
        if agent.id not in known:
            db.add(GroupMember(group_id=group_id, agent_id=agent.id, status="invited"))
    group.status = "negotiating"
    return group


async def _load_meta(db, agents: list) -> dict[str, dict]:
    """成员名片里的事实数据：实时负载与历史成功率，由群服务器提供。"""
    rows = await db.execute(
        select(SubTask.agent_id, func.count())
        .where(SubTask.status.in_(("running", "healing", "verifying")))
        .where(SubTask.agent_id.isnot(None))
        .group_by(SubTask.agent_id)
    )
    running = {agent_id: int(count) for agent_id, count in rows.all()}
    try:
        from app.core.agent_metrics import success_rates

        rates = await success_rates([a.id for a in agents])
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时成功率不参与，不阻断协商
        logger.warning(f"[Group] 成功率不可用，名片不带成功率: {exc}")
        rates = {}
    return {
        a.id: {"load": running.get(a.id, 0), "success_rate": rates.get(a.id)} for a in agents
    }


def _agent_task_token(agent) -> str:
    token = ""
    if getattr(agent, "auth_token_enc", ""):
        try:
            from app.schemas.agent import decrypt_api_key

            token = decrypt_api_key(agent.auth_token_enc)
        except Exception as exc:  # noqa: BLE001 - 解密失败回退共享令牌
            logger.warning(f"[Group] 解密 Agent {agent.id[:8]} 专属令牌失败: {exc}")
    return token or settings.agent_task_token or settings.agent_token


async def _proxy_tokens(db, task_id: str, agents: list, owner_id: str, ttl: int) -> dict[str, dict]:
    """给每个成员签发短期模型代理令牌：Agent 发言要调模型，但密钥不出后端。

    口径与任务下发一致：优先用该 Agent 自己登记的模型配置，取不到再回退任务
    归属用户的默认配置；都没有则不下发，Agent 用本地配置。
    """
    from app.core.llm_client import (
        resolve_agent_config_by_id,
        resolve_registered_agent_config,
    )
    from app.core.llm_token import create_agent_llm_token

    tokens: dict[str, dict] = {}
    default_cfg = None
    for agent in agents:
        cfg = None
        try:
            cfg = await resolve_agent_config_by_id(db, agent.id, owner_id=owner_id or None)
            if cfg is None:
                if default_cfg is None:
                    default_cfg = await resolve_registered_agent_config(
                        db, owner_id=owner_id or None
                    )
                cfg = default_cfg
        except Exception as exc:  # noqa: BLE001 - 未登记模型时由 Agent 本地配置兜底
            logger.warning(f"[Group] 解析 Agent {agent.id[:8]} 模型配置失败: {exc}")
        if cfg is None:
            continue
        tokens[agent.id] = {
            "token": create_agent_llm_token(task_id, agent.id, ttl),
            "model": cfg.model,
            "provider": cfg.provider,
        }
    return tokens


async def speak_to_agent(agent, payload: dict) -> dict:
    """把群消息推给一个 Agent，取回它的表态（HTTP 同步返回，Agent 内部调一次 LLM）。"""
    headers = {}
    token = _agent_task_token(agent)
    if token:
        headers["X-Agent-Token"] = token
    timeout = max(5, int(settings.team_group_speak_timeout_seconds))
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            agent.endpoint.rstrip("/") + "/group/speak", json=payload, headers=headers
        )
    if resp.status_code == 404:
        raise types.GroupSpeakUnsupported(f"Agent {agent.id[:8]} 未实现 /group/speak")
    resp.raise_for_status()
    if len(resp.content) > protocol._MAX_SPEAK_RESPONSE_BYTES:
        raise ValueError("group speak 响应体超过上限")
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _speak_payload(
    *,
    group_id: str,
    task_id: str,
    round_no: int,
    phase: str,
    level: int,
    agent,
    profile: dict,
    task_text: str,
    cards: list[dict],
    transcript: list[dict],
    draft_view: dict,
    proxy: dict | None,
) -> dict:
    """群服务器推给 Agent 的发言请求：群名片 + 议题 + 聊天记录 + 草案。"""
    payload = {
        "session_id": group_id,
        "task_id": task_id,
        "round": round_no,
        "phase": phase,
        "level": level,
        "agent_id": agent.id,
        "profile": {
            "name": getattr(agent, "name", agent.id),
            "type": getattr(agent, "type", ""),
            "capabilities": getattr(agent, "capabilities", None) or [],
            "load": profile.get("load", 0),
            "success_rate": profile.get("success_rate"),
        },
        "task": task_text,
        "nodes": cards,
        "transcript": transcript,
        "draft": draft_view,
        # 后端等待本次发言的秒数：Agent 据此给模型调用设上限，避免白跑
        "speak_timeout": int(settings.team_group_speak_timeout_seconds),
    }
    if proxy:
        payload["model_proxy"] = proxy
    return payload
