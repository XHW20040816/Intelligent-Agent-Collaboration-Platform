"""IM 群聊式动态成团（IoA 风格）：把"谁来干"从编排器打分改为 Agent 自主协商。

把一次任务的群聊看作一个多智能体系统（MAS）：
- Agent：有自主性的成员。是否入群、认领哪个节点，由它自己调用 LLM 决定；
- Group：一个 MAS 实例，一个任务一个群；每个 DAG 层是一个"议题"；
- 群服务器（本模块）：只负责路由、落库、轮次计数与终止判定，不替 Agent 表态；
- 群公约（charter）：协商结论，含成员、分工、争议处理、共识程度与回退标注。

每个议题的协议（轮数上限 team_group_max_rounds）：
  0. 发议题：编排器把本层待认领节点发进群（首层 GROUP_CREATE，其后 CHAT）；
  1. 自评：每个在线 Agent 表态 JOIN / DECLINE，入群者可同时认领节点；
  2. 协商：已入群成员看到彼此认领后可改口、让出（yield）或退出（LEAVE）；
  3. 确认：群服务器按认领汇总分工草案（COMMIT），被指派的成员 CONFIRM。

边界（如实标注，不冒充结果）：
- 决策是分散的（认领全部来自 Agent 自己的发言），传输是集中的（经后端转发）；
- 未被认领的节点、或整层无人有效响应时，回退到集中式合同网授标
  （team_formation.form_team），并在公约里标 source=fallback；
- 群聊记录对 Agent 是不可信数据：群服务器只接受"发言人自己"的认领，
  节点不在本议题内、或发言人未入群的认领一律丢弃。

纯函数（解析、认领合并、草案、共识）不依赖数据库，便于单测。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
from loguru import logger
from sqlalchemy import func, select

from app.config import settings
from app.core.agent_scope import agent_owner_scope
from app.core.ioa_protocol import Performative, create_envelope
from app.core.sanitize import redact_sensitive
from app.core.team_formation import (
    BROADCAST,
    ORCHESTRATOR_ID,
    fit_of,
    form_team,
)
from app.models.agent import Agent
from app.models.group import AgentGroup, GroupMember, new_group_id
from app.models.message import Message
from app.models.task import SubTask

PROTOCOL = "ioa-im-group-v1"

ACTIONS = ("join", "decline", "propose", "chat", "leave", "confirm", "reject", "silent")
_ACTION_ALIASES = {
    "accept": "confirm",
    "agree": "confirm",
    "approved": "confirm",
    "refuse": "decline",
    "reject_invite": "decline",
    "withdraw": "leave",
    "quit": "leave",
    "bid": "propose",
    "claim": "propose",
    "say": "chat",
    "speak": "chat",
    "pass": "silent",
    "none": "silent",
}
MAX_TEXT_CHARS = 300
MAX_REASON_CHARS = 200
# 送给模型的群聊记录上限：超长会抬高成本与超时风险，更早的发言被截断
TRANSCRIPT_CHARS = 4000
_MAX_SPEAK_RESPONSE_BYTES = 256 * 1024


# ═══════════════════════════════════════════════════════════════════
# 纯函数：发言解析 / 认领合并 / 草案 / 共识
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Claim:
    """某 Agent 对某节点的一次认领。"""

    node_id: str
    agent_id: str
    confidence: float
    reason: str
    round_no: int = 0

    def to_dict(self) -> dict:
        """转为可写入群公约 / 日志的字典。"""
        return {
            "node_id": self.node_id,
            "agent_id": self.agent_id,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "round": self.round_no,
        }


@dataclass
class Utterance:
    """Agent 在群里的一次表态。action=silent 表示未给出有效发言。"""

    agent_id: str
    action: str = "silent"
    text: str = ""
    claims: list[Claim] = field(default_factory=list)
    yields: list[str] = field(default_factory=list)
    error: str = ""

    def is_silent(self) -> bool:
        """是否为无有效内容的表态（未入群、未认领、未让出）。"""
        return self.action == "silent" and not self.claims and not self.yields

    def performative(self) -> Performative:
        """把表态动作映射为 IoA 语用行为。"""
        return {
            "join": Performative.JOIN,
            "decline": Performative.DECLINE,
            "leave": Performative.LEAVE,
            "confirm": Performative.CONFIRM,
            "reject": Performative.REJECT,
        }.get(
            self.action,
            Performative.PROPOSE if self.claims or self.yields else Performative.CHAT,
        )


def normalize_action(value: object) -> str:
    """把 Agent 返回的动作文本归一化为标准动作，无法识别时按 silent 处理。"""
    text = str(value or "").strip().lower().replace("-", "_").strip()
    text = _ACTION_ALIASES.get(text, text)
    return text if text in ACTIONS else "silent"


def _confidence_of(value: object) -> float:
    """把 0.8 / "0.8" / "80%" / 80 统一成 0~1；无法解析时给中性值 0.5。"""
    try:
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("%"):
                number = float(text[:-1]) / 100.0
            else:
                number = float(text)
        else:
            number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.5
    if number > 1.0:
        number = number / 100.0
    return min(1.0, max(0.0, number))


def parse_speak(
    data: object,
    agent_id: str,
    allowed_nodes: set[str] | list[str],
    round_no: int = 0,
) -> Utterance:
    """把 Agent 的回复规整为 Utterance。

    容错范围：claims 可写成列表或 {node_id: confidence} 字典；只保留本议题内
    的节点；无法识别的 action 记为 silent（不算有效响应，也不参与授标）。
    """
    allowed = set(allowed_nodes)
    if not isinstance(data, dict):
        return Utterance(agent_id=agent_id, error="回复不是 JSON 对象")

    action = normalize_action(data.get("action"))
    text = str(data.get("text") or data.get("speak") or "").strip()[:MAX_TEXT_CHARS]
    claims: list[Claim] = []
    raw_claims = data.get("claims")
    if isinstance(raw_claims, dict):
        raw_claims = [{"node_id": k, "confidence": v} for k, v in raw_claims.items()]
    for item in raw_claims if isinstance(raw_claims, list) else []:
        if isinstance(item, str):
            item = {"node_id": item}
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("node_id") or item.get("node") or "").strip()
        if node_id not in allowed:
            continue
        claims.append(
            Claim(
                node_id=node_id,
                agent_id=agent_id,
                confidence=_confidence_of(item.get("confidence")),
                reason=str(item.get("reason") or "")[:MAX_REASON_CHARS],
                round_no=round_no,
            )
        )
    raw_yields = data.get("yields") or []
    if isinstance(raw_yields, str):
        raw_yields = [raw_yields]
    yields = [str(n).strip() for n in raw_yields if str(n).strip() in allowed]
    # 只给了认领、没写 action：按"提出认领"处理，后续阶段再决定是否算入群
    if action == "silent" and (claims or yields):
        action = "propose"
    return Utterance(agent_id=agent_id, action=action, text=text, claims=claims, yields=yields)


def apply_utterance(claims: dict[str, list[Claim]], utt: Utterance) -> None:
    """把一次表态并入认领表（原地修改）。

    同一 Agent 对同一节点只保留最新一次认领；leave 清空其全部认领。
    """
    if utt.action == "leave":
        for items in claims.values():
            items[:] = [c for c in items if c.agent_id != utt.agent_id]
        return
    for node_id in utt.yields:
        items = claims.get(node_id)
        if items is not None:
            items[:] = [c for c in items if c.agent_id != utt.agent_id]
    for claim in utt.claims:
        items = claims.setdefault(claim.node_id, [])
        items[:] = [c for c in items if c.agent_id != utt.agent_id]
        items.append(claim)


@dataclass
class Assignment:
    """某个节点最终指派给哪个 Agent，以及认领时的信心。"""
    node_id: str
    agent_id: str
    confidence: float
    contested: bool
    candidates: list[dict]

    def to_dict(self) -> dict:
        """转为可写入群公约 / 日志的字典。"""
        return {
            "agent_id": self.agent_id,
            "confidence": round(self.confidence, 3),
            "contested": self.contested,
            "candidates": self.candidates,
        }


def _claim_rank(claim: Claim, meta: dict[str, dict]) -> tuple:
    info = meta.get(claim.agent_id, {})
    rate = info.get("success_rate")
    return (
        -claim.confidence,
        int(info.get("load") or 0),
        -(rate if rate is not None else 0.5),
        claim.agent_id,
    )


def draft_assignment(claims: dict[str, list[Claim]], meta: dict[str, dict]) -> dict[str, Assignment]:
    """按认领汇总分工草案：同一节点多人认领时视为争议。

    争议先由成员在协商轮自行让出；仍未让出时按群规处理——信心高者优先，
    相同则负载低者优先，再比历史成功率，最后按 ID 保证结果确定。
    """
    draft: dict[str, Assignment] = {}
    for node_id, items in claims.items():
        ranked = sorted(items, key=lambda c: _claim_rank(c, meta))
        if not ranked:
            continue
        winner = ranked[0]
        draft[node_id] = Assignment(
            node_id=node_id,
            agent_id=winner.agent_id,
            confidence=winner.confidence,
            contested=len(ranked) > 1,
            candidates=[
                {"agent_id": c.agent_id, "confidence": round(c.confidence, 3)} for c in ranked
            ],
        )
    return draft


def consensus_of(assignments: dict[str, Assignment], confirmed: set[str]) -> str:
    """共识程度：full=被指派者全部确认；partial=部分确认；unconfirmed=无人确认。"""
    assigned = {a.agent_id for a in assignments.values()}
    if not assigned:
        return "full"
    agreed = assigned & confirmed
    if agreed == assigned:
        return "full"
    return "partial" if agreed else "unconfirmed"


def choose_members(agents: list, subtasks: list, limit: int | None = None) -> list:
    """决定本议题邀请谁进群：所有在线 Agent 都有机会（自由入群）。

    成员数超过上限时优先保留"类型或能力匹配本层任一节点"的 Agent，其余按
    负载从低到高保留。
    """
    limit = limit or settings.team_group_max_members
    nodes = [
        SimpleNamespace(
            agent_type=(getattr(st, "input_data", None) or {}).get("agent_type", ""),
            description=getattr(st, "description", ""),
        )
        for st in subtasks
    ]

    def fits(agent) -> bool:
        return any(any(fit_of(node, agent)) for node in nodes)

    def load(agent) -> int:
        return 1 if getattr(agent, "status", "") == "busy" else 0

    ordered = sorted(agents, key=lambda a: (not fits(a), load(a), str(a.id)))
    return ordered[: max(1, limit)]


def build_transcript(entries: list[dict], names: dict[str, str]) -> list[dict]:
    """给 Agent 看的群聊记录：只保留发言必需字段，并按字符预算截断早期发言。"""
    transcript: list[dict] = []
    used = 0
    for entry in reversed(entries):
        item = {
            "round": entry.get("round", 0),
            "sender": names.get(entry.get("sender_id", ""), entry.get("sender_id", "")),
            "sender_type": entry.get("sender_type", ""),
            "action": entry.get("action", ""),
            "text": entry.get("text", ""),
            "claims": entry.get("claims", []),
        }
        size = sum(len(str(v)) for v in item.values())
        if transcript and used + size > TRANSCRIPT_CHARS:
            break
        transcript.append(item)
        used += size
    transcript.reverse()
    return transcript


# ═══════════════════════════════════════════════════════════════════
# 协商编排
# ═══════════════════════════════════════════════════════════════════

@dataclass
class LevelResult:
    """一个议题（DAG 层）的协商结论。"""

    level: int
    status: str  # formed | fallback | interrupted（协商中被取消，未改绑节点）
    consensus: str
    assignments: dict
    fallback_nodes: list[str] = field(default_factory=list)
    rounds: int = 0
    llm_calls: int = 0

    def summary(self) -> dict:
        """返回本层协商结果的摘要（状态、共识、分工、回退等）。"""
        return {
            "level": self.level,
            "status": self.status,
            "consensus": self.consensus,
            "assignments": {k: v["agent_id"] for k, v in self.assignments.items()},
            "fallback_nodes": self.fallback_nodes,
            "rounds": self.rounds,
            "llm_calls": self.llm_calls,
        }


class GroupSpeakUnsupported(Exception):
    """Agent 没有实现 /group/speak（旧版 Agent），按未响应处理。"""


class _NegotiationInterrupted(Exception):
    """协商期间任务被取消。"""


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
            charter={"protocol": PROTOCOL, "levels": {}},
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
        raise GroupSpeakUnsupported(f"Agent {agent.id[:8]} 未实现 /group/speak")
    resp.raise_for_status()
    if len(resp.content) > _MAX_SPEAK_RESPONSE_BYTES:
        raise ValueError("group speak 响应体超过上限")
    data = resp.json()
    return data if isinstance(data, dict) else {}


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
) -> LevelResult:
    """为一个 DAG 层在群内协商分工，并把结论绑定到子任务（调用方负责最终提交）。

    speak 参数用于单测注入替身，签名 (agent, payload) -> dict。
    """
    speak = speak or speak_to_agent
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
    members = choose_members(agents, subtasks)
    if not members:
        logger.info(f"[Group] 任务 {task.id[:8]} 第 {level} 层无在线 Agent，直接回退授标")
        return await _fallback_level(db, task, level, subtasks, agents, "无在线 Agent")

    group = await ensure_group(db, task, members)
    await db.commit()
    group_id = group.id
    names = {a.id: getattr(a, "name", a.id) for a in members}
    types = {a.id: str(getattr(a, "type", "")) for a in members}
    meta = await _load_meta(db, members)
    allowed = {st.node_id for st in subtasks}
    cards = _node_cards(subtasks, names)
    task_text = str((subtasks[0].input_data or {}).get("task") or "")[:500]

    # 议题 0：群主发本层待认领节点。首层为建群，其后是同一群里的新议题。
    _add_message(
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
    proxies = await _proxy_tokens(db, task.id, members, owner_id, ttl)

    claims: dict[str, list[Claim]] = {}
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
    draft: dict[str, Assignment] = {}

    async def _round(phase: str, audience: list) -> list[Utterance]:
        nonlocal rounds, llm_calls
        if not audience:
            return []
        if await check_cancellation(task.id):
            raise _NegotiationInterrupted()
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
            _speak_payload(
                group_id=group_id,
                task_id=task.id,
                round_no=round_no,
                phase=phase,
                level=level,
                agent=agent,
                profile=meta.get(agent.id, {}),
                task_text=task_text,
                cards=cards,
                transcript=build_transcript(history, names),
                draft_view=draft_view if phase == "confirm" else {},
                proxy=proxies.get(agent.id),
            )
            for agent in audience
        ]

        async def _one(agent, payload):
            try:
                data = await speak(agent, payload)
            except GroupSpeakUnsupported as exc:
                return Utterance(agent_id=agent.id, error=str(exc))
            except Exception as exc:  # noqa: BLE001 - 单个成员失败不影响其他成员
                logger.warning(f"[Group] Agent {agent.id[:8]} 第 {round_no} 轮发言失败: {exc}")
                return Utterance(agent_id=agent.id, error=f"{type(exc).__name__}: {exc}")

            utt = parse_speak(data, agent.id, allowed, round_no)
            # 确认轮的表态是针对草案的，不携带新认领
            if phase == "confirm":
                utt.claims, utt.yields = [], []
                utt.action = utt.action if utt.action in ("confirm", "reject") else "silent"
            return utt

        utterances = await asyncio.gather(*[_one(a, p) for a, p in zip(audience, payloads)])

        for utt in utterances:
            member = member_rows.get(utt.agent_id)
            if utt.is_silent():
                # 未响应也要留痕：审计时能看出"谁没说话"，不混入协商发言
                _add_message(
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
                    apply_utterance(claims, utt)
                    if member is not None:
                        member.status = "joined"
                        member.joined_at = member.joined_at or _utcnow()
                elif member is not None:
                    member.status = "declined" if utt.action == "decline" else "silent"
            elif phase == "negotiate":
                if not utt.is_silent() and utt.agent_id in joined:
                    apply_utterance(claims, utt)
                    if utt.action == "leave":
                        joined.discard(utt.agent_id)
                        if member is not None:
                            member.status = "left"
                            member.left_at = _utcnow()
            else:  # confirm
                if utt.action == "confirm":
                    confirmed.add(utt.agent_id)
                elif utt.action == "reject":
                    # 不接受草案：撤回它对被指派节点的认领，相关节点改走回退
                    for node_id, assignment in list(draft.items()):
                        if assignment.agent_id == utt.agent_id:
                            claims.pop(node_id, None)

            _add_message(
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
                draft = draft_assignment(claims, meta)
                audience = [a for a in members if a.id in {x.agent_id for x in draft.values()}]
                _add_message(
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
    except _NegotiationInterrupted:
        # 不往上抛 CancelledError：交还给执行引擎原有的取消分支去收敛任务状态
        logger.info(f"[Group] 任务 {task.id[:8]} 协商中收到取消信号，停止协商")
        return LevelResult(
            level=level, status="interrupted", consensus="unconfirmed", assignments={}
        )

    draft = draft_assignment(claims, meta)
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
                    agent_type=_agent_type_of(st),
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
    consensus = consensus_of(draft, confirmed) if draft else "unconfirmed"
    status = "formed" if not fallback_nodes else "fallback"
    if status == "fallback":
        group.fallback_levels = int(group.fallback_levels or 0) + 1
    group.llm_calls = int(group.llm_calls or 0) + llm_calls

    for st in subtasks:
        _bind_subtask(
            st,
            assignments.get(st.node_id or "", {}).get("agent_id"),
            {
                "protocol": PROTOCOL,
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
    return LevelResult(
        level=level,
        status=status,
        consensus=consensus,
        assignments=assignments,
        fallback_nodes=fallback_nodes,
        rounds=rounds,
        llm_calls=llm_calls,
    )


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


def _bind_subtask(subtask: SubTask, agent_id: str | None, charter: dict) -> None:
    subtask.agent_id = agent_id
    data = dict(subtask.input_data or {})
    data["team_charter"] = charter
    # JSON 列只有整体重新赋值才会被 SQLAlchemy 识别为变更
    subtask.input_data = data


async def _fallback_level(
    db, task, level: int, subtasks: list[SubTask], agents: list, reason: str
) -> LevelResult:
    """整层回退：沿用集中式合同网授标，结论如实标注 fallback。"""
    awards = form_team(
        [
            SimpleNamespace(
                node_id=st.node_id,
                agent_type=_agent_type_of(st),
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
                "protocol": PROTOCOL,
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
    return LevelResult(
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
    speak = speak or speak_to_agent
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
    members = choose_members(agents, [subtask])
    if not members:
        return None

    group_id = group.id
    names = {a.id: getattr(a, "name", a.id) for a in members}
    types = {a.id: str(getattr(a, "type", "")) for a in members}
    meta = await _load_meta(db, members)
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
    _add_message(
        db,
        subtask.task_id,
        group_id,
        round_no,
        ORCHESTRATOR_ID,
        Performative.REQUEST_HELP,
        {
            "kind": "help",
            "level": charter.get("level", 0),
            "node": _node_cards([subtask], names)[0],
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
    proxies = await _proxy_tokens(db, subtask.task_id, members, owner_id, ttl)
    help_info = {
        "node_id": node_id,
        "description": subtask.description or "",
        "failed_agent": failed_name,
        "reason": (reason or "")[:300],
    }

    async def _ask(agent):
        payload = _speak_payload(
            group_id=group_id,
            task_id=subtask.task_id,
            round_no=round_no,
            phase="help",
            level=int(charter.get("level", 0)),
            agent=agent,
            profile=meta.get(agent.id, {}),
            task_text=str((subtask.input_data or {}).get("task") or "")[:500],
            cards=_node_cards([subtask], names),
            transcript=build_transcript(entries, names),
            draft_view={},
            proxy=proxies.get(agent.id),
        )
        payload["help"] = help_info
        try:
            data = await speak(agent, payload)
        except Exception as exc:  # noqa: BLE001 - 单个成员不响应不影响其他人
            logger.warning(f"[Group] 求助时 Agent {agent.id[:8]} 未响应: {exc}")
            return Utterance(agent_id=agent.id, error=f"{type(exc).__name__}: {exc}")
        return parse_speak(data, agent.id, {node_id}, round_no)

    utterances = list(await asyncio.gather(*[_ask(a) for a in members]))
    group.llm_calls = int(group.llm_calls or 0) + len(members)
    member_rows = {
        m.agent_id: m
        for m in (
            await db.execute(select(GroupMember).where(GroupMember.group_id == group_id))
        ).scalars().all()
    }

    willing: list[Claim] = []
    for utt in utterances:
        member = member_rows.get(utt.agent_id)
        if utt.is_silent():
            _add_message(
                db, subtask.task_id, group_id, round_no, ORCHESTRATOR_ID, Performative.INFORM,
                {"kind": "note", "text": f"{names.get(utt.agent_id, utt.agent_id)} 未响应求助", "about": utt.agent_id},
            )
            continue
        take_it = utt.action == "join" or (utt.action == "propose" and utt.claims)
        if take_it:
            claim = utt.claims[0] if utt.claims else Claim(node_id, utt.agent_id, 0.5, utt.text, round_no)
            willing.append(claim)
        _add_message(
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
        best = sorted(willing, key=lambda c: _claim_rank(c, meta))[0]
        helper = next(a for a in members if a.id == best.agent_id)
        _add_message(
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
                group.closed_at = _utcnow()
                await db.commit()
    except Exception as exc:  # noqa: BLE001 - 群状态收敛失败不应改变任务结论
        logger.warning(f"[Group] 任务 {task_id[:8]} 群状态收敛失败: {exc}")
