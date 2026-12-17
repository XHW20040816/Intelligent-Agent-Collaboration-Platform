"""`group_negotiation` 的 types 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from dataclasses import dataclass, field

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
