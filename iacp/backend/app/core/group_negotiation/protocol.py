"""`group_negotiation` 的 protocol 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.core.ioa_protocol import Performative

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


TRANSCRIPT_CHARS = 4000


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
