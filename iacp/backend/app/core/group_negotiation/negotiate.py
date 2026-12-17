"""`group_negotiation` 的 negotiate 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from loguru import logger
from sqlalchemy import select

from app.config import settings
from app.core.agent_scope import agent_owner_scope
from app.core.ioa_protocol import Performative
from app.core.team_formation import (
    ORCHESTRATOR_ID,
    form_team,
)
from app.models.agent import Agent
from app.models.group import AgentGroup, GroupMember
from app.models.message import Message
from app.models.task import SubTask

from . import assignment as assignment_mod
from . import protocol, session
from . import types as types_mod


def _phases_for(budget: int) -> list[str]:
    """轮数预算 → 阶段序列：自评 → 协商×(n) → 确认（预算 ≥3 时才有确认轮）。"""
    budget = max(1, budget)
    phases = ["assess"]
    negotiate = budget - 2 if budget >= 3 else budget - 1
    phases += ["negotiate"] * max(0, negotiate)
    if budget >= 3:
        phases.append("confirm")
    return phases


async def negotiate_level(
    db,
    task,
    level: int,
    subtasks: list[SubTask],
    owner_id: str = "",
    speak=None,
) -> types_mod.LevelResult:
    """为一个 DAG 层在群内协商分工，并把结论绑定到子任务（调用方负责最终提交）。

    speak 参数用于单测注入替身，签名 (agent, payload) -> dict。
    """
    speak = speak or session.speak_to_agent
    from app.core.redis_client import check_cancellation, touch_task_heartbeat

    started_at = time.monotonic()
    agents = [
        a
        for a in (
            await db.execute(
                select(Agent).where(
                    Agent.status.in_(["online", "busy"]),
                    agent_owner_scope(owner_id),
                )
            )
        ).scalars().all()
        if a.endpoint
    ]
    members = assignment_mod.choose_members(agents, subtasks)
    if not members:
        logger.info(f"[Group] 任务 {task.id[:8]} 第 {level} 层无在线 Agent，直接回退授标")
        return await _fallback_level(db, task, level, subtasks, agents, "无在线 Agent")

    group = await session.ensure_group(db, task, members)
    await db.commit()
    group_id = group.id
    names = {a.id: getattr(a, "name", a.id) for a in members}
    types = {a.id: str(getattr(a, "type", "")) for a in members}
    meta = await session._load_meta(db, members)
    allowed = {st.node_id for st in subtasks}
    cards = session._node_cards(subtasks, names)
    task_text = str((subtasks[0].input_data or {}).get("task") or "")[:500]

    # 议题 0：群主发本层待认领节点。首层为建群，其后是同一群里的新议题。
    session._add_message(
        db,
        task.id,
        group_id,
        group.round,
        ORCHESTRATOR_ID,
        Performative.GROUP_CREATE if group.round == 0 else Performative.CHAT,
        {
            "kind": "topic",
            "level": level,
            "task": task_text,
            "nodes": cards,
            "members": [
                {"agent_id": a.id, "name": names[a.id], "type": types[a.id]} for a in members
            ],
        },
    )

    ttl = int(settings.team_group_speak_timeout_seconds) * (
        int(settings.team_group_max_rounds) + 2
    ) + 60
    proxies = await session._proxy_tokens(db, task.id, members, owner_id, ttl)

    claims: dict[str, list[protocol.Claim]] = {}
    joined: set[str] = set()
    confirmed: set[str] = set()
    history: list[dict] = []
    member_rows = {
        m.agent_id: m
        for m in (
            await db.execute(select(GroupMember).where(GroupMember.group_id == group_id))
        ).scalars().all()
    }
    rounds = 0
    llm_calls = 0
    draft: dict[str, assignment_mod.Assignment] = {}

    async def _round(phase: str, audience: list) -> list[protocol.Utterance]:
        nonlocal rounds, llm_calls
        if not audience:
            return []
        if await check_cancellation(task.id):
            raise types_mod._NegotiationInterrupted()
        await touch_task_heartbeat(task.id)
        group.round += 1
        await db.commit()
        round_no = group.round
        rounds += 1
        llm_calls += len(audience)
        draft_view = {
            node_id: {"agent_name": names.get(a.agent_id, a.agent_id), "confidence": a.confidence}
            for node_id, a in draft.items()
        }
        payloads = [
            session._speak_payload(
                group_id=group_id,
                task_id=task.id,
                round_no=round_no,
                phase=phase,
                level=level,
                agent=agent,
                profile=meta.get(agent.id, {}),
                task_text=task_text,
                cards=cards,
                transcript=assignment_mod.build_transcript(history, names),
                draft_view=draft_view if phase == "confirm" else {},
                proxy=proxies.get(agent.id),
            )
            for agent in audience
        ]

        async def _one(agent, payload):
            try:
                data = await speak(agent, payload)
            except types_mod.GroupSpeakUnsupported as exc:
                return protocol.Utterance(agent_id=agent.id, error=str(exc))
            except Exception as exc:  # noqa: BLE001 - 单个成员失败不影响其他成员
                logger.warning(f"[Group] Agent {agent.id[:8]} 第 {round_no} 轮发言失败: {exc}")
                return protocol.Utterance(agent_id=agent.id, error=f"{type(exc).__name__}: {exc}")

            utt = protocol.parse_speak(data, agent.id, allowed, round_no)
            # 确认轮的表态是针对草案的，不携带新认领
            if phase == "confirm":
                utt.claims, utt.yields = [], []
                utt.action = utt.action if utt.action in ("confirm", "reject") else "silent"
            return utt

        utterances = await asyncio.gather(*[_one(a, p) for a, p in zip(audience, payloads, strict=False)])

        for utt in utterances:
            member = member_rows.get(utt.agent_id)
            if utt.is_silent():
                # 未响应也要留痕：审计时能看出"谁没说话"，不混入协商发言
                session._add_message(
                    db,
                    task.id,
                    group_id,
                    round_no,
                    ORCHESTRATOR_ID,
                    Performative.INFORM,
                    {
                        "kind": "note",
                        "text": f"{names.get(utt.agent_id, utt.agent_id)} 未给出有效表态",
                        "about": utt.agent_id,
                        "reason": utt.error,
                    },
                )
                if member is not None and member.status == "invited":
                    member.status = "silent"
                continue

            if phase == "assess":
                joining = utt.action == "join" or (utt.action == "propose" and utt.claims)
                if joining:
                    joined.add(utt.agent_id)
                    protocol.apply_utterance(claims, utt)
                    if member is not None:
                        member.status = "joined"
                        member.joined_at = member.joined_at or session._utcnow()
                elif member is not None:
                    member.status = "declined" if utt.action == "decline" else "silent"
            elif phase == "negotiate":
                if not utt.is_silent() and utt.agent_id in joined:
                    protocol.apply_utterance(claims, utt)
                    if utt.action == "leave":
                        joined.discard(utt.agent_id)
                        if member is not None:
                            member.status = "left"
                            member.left_at = session._utcnow()
            else:  # confirm
                if utt.action == "confirm":
                    confirmed.add(utt.agent_id)
                elif utt.action == "reject":
                    # 不接受草案：撤回它对被指派节点的认领，相关节点改走回退
                    for node_id, assignment in list(draft.items()):
                        if assignment.agent_id == utt.agent_id:
                            claims.pop(node_id, None)

            session._add_message(
                db,
                task.id,
                group_id,
                round_no,
                utt.agent_id,
                utt.performative(),
                {
                    "kind": "speak",
                    "phase": phase,
                    "level": level,
                    "action": utt.action,
                    "text": utt.text,
                    "claims": [c.to_dict() for c in utt.claims],
                    "yields": utt.yields,
                },
            )
            history.append(
                {
                    "round": round_no,
                    "sender_id": utt.agent_id,
                    "sender_type": types.get(utt.agent_id, ""),
                    "action": utt.action,
                    "text": utt.text,
                    "claims": [
                        {"node_id": c.node_id, "confidence": round(c.confidence, 2)}
                        for c in utt.claims
                    ],
                    "yields": utt.yields,
                }
            )
            if member is not None:
                member.speaks = int(member.speaks or 0) + 1
                member.last_action = {
                    "level": level,
                    "round": round_no,
                    "action": utt.action,
                }
        await db.commit()
        return list(utterances)

    try:
        for phase in _phases_for(int(settings.team_group_max_rounds)):
            if phase == "assess":
                audience = list(members)
            elif phase == "negotiate":
                audience = [a for a in members if a.id in joined]
            else:
                draft = assignment_mod.draft_assignment(claims, meta)
                audience = [a for a in members if a.id in {x.agent_id for x in draft.values()}]
                session._add_message(
                    db,
                    task.id,
                    group_id,
                    group.round,
                    ORCHESTRATOR_ID,
                    Performative.COMMIT,
                    {
                        "kind": "commit",
                        "level": level,
                        "text": "请确认草案中分给你的节点；不接受请回复 reject 并说明原因。",
                        "assignments": {
                            node_id: {
                                "agent_id": a.agent_id,
                                "agent_name": names.get(a.agent_id, a.agent_id),
                                "contested": a.contested,
                            }
                            for node_id, a in draft.items()
                        },
                    },
                )
            utterances = await _round(phase, audience)
            if phase == "assess" and all(u.is_silent() for u in utterances):
                # 整层无人有效响应（模型不可用/旧版 Agent）：不浪费后续轮次
                logger.warning(
                    f"[Group] 任务 {task.id[:8]} 第 {level} 层自评轮无人有效响应，回退授标"
                )
                return await _fallback_level(db, task, level, subtasks, agents, "自评轮无人有效响应")
    except types_mod._NegotiationInterrupted:
        # 不往上抛 CancelledError：交还给执行引擎原有的取消分支去收敛任务状态
        logger.info(f"[Group] 任务 {task.id[:8]} 协商中收到取消信号，停止协商")
        return types_mod.LevelResult(
            level=level, status="interrupted", consensus="unconfirmed", assignments={}
        )

    draft = assignment_mod.draft_assignment(claims, meta)
    fallback_nodes = [st.node_id for st in subtasks if st.node_id not in draft]
    assignments: dict[str, dict] = {}
    for node_id, assignment in draft.items():
        assignments[node_id] = {**assignment.to_dict(), "source": "negotiated"}
    if fallback_nodes:
        # 未被认领的节点回退到集中式授标：任务不能因为没人认领而停摆
        awards = form_team(
            [
                SimpleNamespace(
                    node_id=st.node_id,
                    agent_type=session._agent_type_of(st),
                    description=st.description or "",
                )
                for st in subtasks
                if st.node_id in fallback_nodes
            ],
            agents,
        )
        for award in awards:
            if award.selected_agent_id:
                assignments[award.node_id] = {
                    "agent_id": award.selected_agent_id,
                    "confidence": 0.0,
                    "contested": False,
                    "candidates": [],
                    "source": "fallback",
                }
            else:
                assignments[award.node_id] = {
                    "agent_id": None,
                    "confidence": 0.0,
                    "contested": False,
                    "candidates": [],
                    "source": "fallback",
                    "note": award.rationale,
                }

    # 草案为空（被指派者全部拒绝）时不能算"全员确认"
    consensus = assignment_mod.consensus_of(draft, confirmed) if draft else "unconfirmed"
    status = "formed" if not fallback_nodes else "fallback"
    if status == "fallback":
        group.fallback_levels = int(group.fallback_levels or 0) + 1
    group.llm_calls = int(group.llm_calls or 0) + llm_calls

    for st in subtasks:
        _bind_subtask(
            st,
            assignments.get(st.node_id or "", {}).get("agent_id"),
            {
                "protocol": protocol.PROTOCOL,
                "group_id": group_id,
                "level": level,
                "rounds": rounds,
                "consensus": consensus,
                "source": assignments.get(st.node_id or "", {}).get("source"),
                "confidence": assignments.get(st.node_id or "", {}).get("confidence"),
            },
        )
    charter = dict(group.charter or {})
    levels = dict(charter.get("levels") or {})
    levels[str(level)] = {
        "status": status,
        "consensus": consensus,
        "assignments": assignments,
        "fallback_nodes": fallback_nodes,
        "rounds": rounds,
        "llm_calls": llm_calls,
        # 本议题从发议题到定团/回退的耗时，对照实验用
        "seconds": round(time.monotonic() - started_at, 1),
        "joined": sorted(joined),
        "confirmed": sorted(confirmed),
    }
    charter["levels"] = levels
    group.charter = charter
    await db.commit()

    logger.info(
        f"[Group] 任务 {task.id[:8]} 第 {level} 层协商结束: status={status} "
        f"consensus={consensus} rounds={rounds} llm_calls={llm_calls} "
        f"joined={len(joined)} fallback_nodes={len(fallback_nodes)}"
    )
    return types_mod.LevelResult(
        level=level,
        status=status,
        consensus=consensus,
        assignments=assignments,
        fallback_nodes=fallback_nodes,
        rounds=rounds,
        llm_calls=llm_calls,
    )


def _bind_subtask(subtask: SubTask, agent_id: str | None, charter: dict) -> None:
    subtask.agent_id = agent_id
    data = dict(subtask.input_data or {})
    data["team_charter"] = charter
    # JSON 列只有整体重新赋值才会被 SQLAlchemy 识别为变更
    subtask.input_data = data


async def _fallback_level(
    db, task, level: int, subtasks: list[SubTask], agents: list, reason: str
) -> types_mod.LevelResult:
    """整层回退：沿用集中式合同网授标，结论如实标注 fallback。"""
    awards = form_team(
        [
            SimpleNamespace(
                node_id=st.node_id,
                agent_type=session._agent_type_of(st),
                description=st.description or "",
            )
            for st in subtasks
        ],
        agents,
    )
    assignments: dict[str, dict] = {}
    for award in awards:
        assignments[award.node_id] = {
            "agent_id": award.selected_agent_id,
            "confidence": 0.0,
            "contested": False,
            "candidates": [],
            "source": "fallback",
            "note": award.rationale,
        }
    for st in subtasks:
        _bind_subtask(
            st,
            assignments.get(st.node_id or "", {}).get("agent_id"),
            {
                "protocol": protocol.PROTOCOL,
                "level": level,
                "consensus": "unconfirmed",
                "source": "fallback",
                "reason": reason,
            },
        )
    group = (
        await db.execute(select(AgentGroup).where(AgentGroup.task_id == task.id))
    ).scalar_one_or_none()
    if group is not None:
        group.fallback_levels = int(group.fallback_levels or 0) + 1
        charter = dict(group.charter or {})
        levels = dict(charter.get("levels") or {})
        levels[str(level)] = {
            "status": "fallback",
            "consensus": "unconfirmed",
            "assignments": assignments,
            "fallback_nodes": [st.node_id for st in subtasks],
            "rounds": 0,
            "llm_calls": 0,
            "reason": reason,
        }
        charter["levels"] = levels
        group.charter = charter
        await db.commit()
    logger.warning(f"[Group] 任务 {task.id[:8]} 第 {level} 层回退集中式授标: {reason}")
    return types_mod.LevelResult(
        level=level,
        status="fallback",
        consensus="unconfirmed",
        assignments=assignments,
        fallback_nodes=[st.node_id for st in subtasks],
    )


async def request_help(
    db,
    subtask: SubTask,
    owner_id: str = "",
    failed_agent_ids: list[str] | None = None,
    reason: str = "",
    speak=None,
) -> Agent | None:
    """执行期群内求助：节点执行失败后，先问群里的成员谁来接手。

    由成员自己决定是否接手（join / decline），群服务器只按信心、负载、成功率
    在愿意者中择一。有人接手则把子任务改绑给它并返回；没人响应返回 None，
    调用方继续走原有的同类型备用 → 降级 → LLM 兜底链路。
    """
    speak = speak or session.speak_to_agent
    group = (
        await db.execute(select(AgentGroup).where(AgentGroup.task_id == subtask.task_id))
    ).scalar_one_or_none()
    if group is None:
        return None
    failed = set(failed_agent_ids or [])
    agents = [
        a
        for a in (
            await db.execute(
                select(Agent).where(
                    Agent.status.in_(["online", "busy"]),
                    agent_owner_scope(owner_id),
                )
            )
        ).scalars().all()
        if a.endpoint and a.id not in failed
    ]
    members = assignment_mod.choose_members(agents, [subtask])
    if not members:
        return None

    group_id = group.id
    names = {a.id: getattr(a, "name", a.id) for a in members}
    types = {a.id: str(getattr(a, "type", "")) for a in members}
    meta = await session._load_meta(db, members)
    node_id = subtask.node_id or ""
    charter = (subtask.input_data or {}).get("team_charter") or {}
    failed_name = ""
    if failed:
        rows = (
            await db.execute(
                select(Agent).where(
                    Agent.id.in_(failed),
                    agent_owner_scope(owner_id),
                )
            )
        ).scalars().all()
        failed_name = "、".join(getattr(a, "name", a.id) for a in rows) or "、".join(sorted(failed))

    group.round += 1
    round_no = group.round
    session._add_message(
        db,
        subtask.task_id,
        group_id,
        round_no,
        ORCHESTRATOR_ID,
        Performative.REQUEST_HELP,
        {
            "kind": "help",
            "level": charter.get("level", 0),
            "node": session._node_cards([subtask], names)[0],
            "failed_agent": failed_name,
            "reason": (reason or "")[:300],
            "text": f"节点 {node_id} 执行失败，请在群内回复是否愿意接手。",
        },
    )
    await db.commit()

    # 最近的群聊记录作为上下文，让成员知道这个节点当初是谁认领的、为什么
    recent = (
        await db.execute(
            select(Message)
            .where(Message.group_id == group_id, Message.performative != Performative.REQUEST_HELP.value)
            .order_by(Message.timestamp.desc(), Message.id.desc())
            .limit(10)
        )
    ).scalars().all()
    entries = []
    for m in reversed(recent):
        content = m.content or {}
        if content.get("kind") == "topic":
            continue
        entries.append(
            {
                "round": m.round or 0,
                "sender_id": m.sender_id,
                "sender_type": "orchestrator" if m.sender_id == ORCHESTRATOR_ID else types.get(m.sender_id, ""),
                "action": content.get("action", content.get("kind", "")),
                "text": content.get("text", ""),
                "claims": content.get("claims", []),
            }
        )
    ttl = int(settings.team_group_speak_timeout_seconds) * 2 + 60
    proxies = await session._proxy_tokens(db, subtask.task_id, members, owner_id, ttl)
    help_info = {
        "node_id": node_id,
        "description": subtask.description or "",
        "failed_agent": failed_name,
        "reason": (reason or "")[:300],
    }

    async def _ask(agent):
        payload = session._speak_payload(
            group_id=group_id,
            task_id=subtask.task_id,
            round_no=round_no,
            phase="help",
            level=int(charter.get("level", 0)),
            agent=agent,
            profile=meta.get(agent.id, {}),
            task_text=str((subtask.input_data or {}).get("task") or "")[:500],
            cards=session._node_cards([subtask], names),
            transcript=assignment_mod.build_transcript(entries, names),
            draft_view={},
            proxy=proxies.get(agent.id),
        )
        payload["help"] = help_info
        try:
            data = await speak(agent, payload)
        except Exception as exc:  # noqa: BLE001 - 单个成员不响应不影响其他人
            logger.warning(f"[Group] 求助时 Agent {agent.id[:8]} 未响应: {exc}")
            return protocol.Utterance(agent_id=agent.id, error=f"{type(exc).__name__}: {exc}")
        return protocol.parse_speak(data, agent.id, {node_id}, round_no)

    utterances = list(await asyncio.gather(*[_ask(a) for a in members]))
    group.llm_calls = int(group.llm_calls or 0) + len(members)
    member_rows = {
        m.agent_id: m
        for m in (
            await db.execute(select(GroupMember).where(GroupMember.group_id == group_id))
        ).scalars().all()
    }

    willing: list[protocol.Claim] = []
    for utt in utterances:
        member = member_rows.get(utt.agent_id)
        if utt.is_silent():
            session._add_message(
                db, subtask.task_id, group_id, round_no, ORCHESTRATOR_ID, Performative.INFORM,
                {"kind": "note", "text": f"{names.get(utt.agent_id, utt.agent_id)} 未响应求助", "about": utt.agent_id},
            )
            continue
        take_it = utt.action == "join" or (utt.action == "propose" and utt.claims)
        if take_it:
            claim = utt.claims[0] if utt.claims else protocol.Claim(node_id, utt.agent_id, 0.5, utt.text, round_no)
            willing.append(claim)
        session._add_message(
            db, subtask.task_id, group_id, round_no, utt.agent_id, utt.performative(),
            {
                "kind": "speak", "phase": "help", "level": charter.get("level", 0), "action": utt.action,
                "text": utt.text, "claims": [c.to_dict() for c in utt.claims], "yields": [],
            },
        )
        if member is not None:
            member.speaks = int(member.speaks or 0) + 1
            member.last_action = {"phase": "help", "round": round_no, "action": utt.action}

    helper: Agent | None = None
    if willing:
        best = sorted(willing, key=lambda c: assignment_mod._claim_rank(c, meta))[0]
        helper = next(a for a in members if a.id == best.agent_id)
        session._add_message(
            db, subtask.task_id, group_id, round_no, ORCHESTRATOR_ID, Performative.INFORM,
            {"kind": "note", "text": f"{names[helper.id]} 接手节点 {node_id}", "about": helper.id, "node_id": node_id},
        )
        data = dict(subtask.input_data or {})
        new_charter = dict(data.get("team_charter") or {})
        new_charter.update({"helped_by": helper.id, "help_round": round_no})
        data["team_charter"] = new_charter
        subtask.input_data = data
        subtask.agent_id = helper.id

    charter_doc = dict(group.charter or {})
    helps = list(charter_doc.get("help") or [])
    helps.append(
        {
            "round": round_no,
            "node_id": node_id,
            "failed_agent": failed_name,
            "asked": [a.id for a in members],
            "willing": [c.agent_id for c in willing],
            "helper": helper.id if helper else None,
        }
    )
    charter_doc["help"] = helps
    group.charter = charter_doc
    await db.commit()

    logger.info(
        f"[Group] 任务 {subtask.task_id[:8]} 节点 {node_id} 群内求助: "
        f"询问 {len(members)} 人，愿意 {len(willing)} 人，"
        f"接手={names.get(helper.id, '') if helper else '无人'}"
    )
    return helper


async def close_task_group(task_id: str, status: str = "closed") -> None:
    """任务结束时收敛群状态（独立会话，失败只记日志，不影响任务终态）。"""
    try:
        from app.db import async_session

        async with async_session() as db:
            group = (
                await db.execute(select(AgentGroup).where(AgentGroup.task_id == task_id))
            ).scalar_one_or_none()
            if group is not None and group.status != status:
                group.status = status
                group.closed_at = session._utcnow()
                await db.commit()
    except Exception as exc:  # noqa: BLE001 - 群状态收敛失败不应改变任务结论
        logger.warning(f"[Group] 任务 {task_id[:8]} 群状态收敛失败: {exc}")
