"""`group_negotiation` 的 assignment 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from app.config import settings
from app.core.team_formation import (
    fit_of,
)

from . import protocol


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


def _claim_rank(claim: protocol.Claim, meta: dict[str, dict]) -> tuple:
    info = meta.get(claim.agent_id, {})
    rate = info.get("success_rate")
    return (
        -claim.confidence,
        int(info.get("load") or 0),
        -(rate if rate is not None else 0.5),
        claim.agent_id,
    )


def draft_assignment(claims: dict[str, list[protocol.Claim]], meta: dict[str, dict]) -> dict[str, Assignment]:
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
        if transcript and used + size > protocol.TRANSCRIPT_CHARS:
            break
        transcript.append(item)
        used += size
    transcript.reverse()
    return transcript
