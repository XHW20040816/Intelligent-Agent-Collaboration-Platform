"""基于能力市场的集中式动态组队（Contract Net 风格），是本系统的任务分配主线。

分工模式在**创建任务时固化**到任务的 dag_definition["team"]["mode"] 与子任务
input_data["team_mode"]，执行期只读这个固化值，不再读全局 TEAM_MODE。因此：
- central（默认主线）：集中式合同网授标，创建任务时一次定岗；
- im_group：IoA 式自由协商，仅作为对照实验组，需显式请求该模式并通过实验开关。

实验开关见 settings.team_experiment_enabled：关闭时，普通请求只能创建 central
任务；开启后可在同一个后端实例内按任务选择 im_group，无需重启进程或改全局配置。

现状修正：任务分配不是"固定 4 个角色轮流上岗"。每个 DAG 节点先由编排器
发起一次能力征集（CALL_FOR_PROPOSALS），在线 Agent 依据"类型/能力匹配 +
语义相关度 + 实时负载 + 历史成功率"形成投标（PROPOSE），编排器择优授标
（ACCEPT_PROPOSAL）并拒绝其余投标（REJECT_PROPOSAL）。

边界（这里是集中式合同网，不是 Agent 间自由协商）：
- 组队是**集中式**的：编排器是唯一决策者，Agent 之间不互相协商、不组建群聊；
  投标由编排器代入 Agent 视角逐项打分得到，并非 Agent 自己发出的消息；
- 投标是**结构化**的：字段固定、可审计，落到 messages 表；
- 允许跨类型授标：当同类型 Agent 不可用或明显更差时，具备对应能力的其它
  类型 Agent 可以中标；但没有能力依据时不会乱点鸳鸯谱。

纯函数部分（评分/授标/信封生成）不依赖数据库，便于单测。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.core.agent_scheduler import load_of, score_agent
from app.core.ioa_protocol import Performative, create_envelope
from app.models.message import Message

ORCHESTRATOR_ID = "orchestrator-01"
BROADCAST = "broadcast"

TEAM_MODE_CENTRAL = "central"
TEAM_MODE_IOA = "im_group"
TEAM_MODES = (TEAM_MODE_CENTRAL, TEAM_MODE_IOA)

# 同类型匹配的权重高于"仅能力匹配"：能力匹配封顶 0.8，避免跨类型 Agent
# 在同等条件下抢走本类型 Agent 的活。
CAPABILITY_MATCH_MAX = 0.8
# 匹配度与调度基分（语义/负载/心跳/成功率）的合成权重
FIT_WEIGHT = 0.45
BASE_WEIGHT = 0.55

_TYPE_SUFFIXES = ("_agent", "-agent", " agent")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_+#.-]{1,}")


def normalize_agent_type(value: str | None) -> str:
    """把 `code_agent` / `Code-Agent` / `code` 统一成 `code`。

    规划侧写的是 `code_agent`，而默认 Agent 的类型是 `code`；不做归一化时
    同类型匹配永远落空，任务会静默退化成"不绑定 Agent"。
    """
    text = str(value or "").strip().lower()
    for suffix in _TYPE_SUFFIXES:
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text.strip("-_ ") or "code"


def normalize_team_mode(value: str | None) -> str:
    """把请求/配置里的分工模式归一成 central 或 im_group。

    别名（ioa / negotiation / free 等）一律归入 im_group（IoA 自由协商），
    其余值（含空值）归入 central。未知值不报错，避免旧配置把任务卡死。
    """
    text = str(value or "").strip().lower().replace("-", "_")
    if text in ("im_group", "ioa", "ioa_group", "negotiation", "free", "free_negotiation"):
        return TEAM_MODE_IOA
    return TEAM_MODE_CENTRAL


def resolve_team_mode(
    explicit: str | None,
    *,
    default: str = TEAM_MODE_CENTRAL,
    experiment_enabled: bool = False,
) -> str:
    """决定新任务采用的分工模式。

    - 未显式指定：用 default（正常部署为 central，即合同网主线）；
    - 显式 central：始终允许；
    - 显式 im_group：属于对照实验组，必须通过实验开关，或整个部署已把
      default 设为 im_group（旧的实验部署方式）。

    返回前做归一化；不允许时抛 ValueError，由 API 层转成 400。
    """
    fallback = normalize_team_mode(default)
    if not str(explicit or "").strip():
        return fallback
    requested = normalize_team_mode(explicit)
    if requested == TEAM_MODE_IOA and fallback != TEAM_MODE_IOA and not experiment_enabled:
        raise ValueError(
            "IoA 自由协商（im_group）仅作为对照实验组：请设置 "
            "TEAM_EXPERIMENT_ENABLED=true 后按任务显式指定，或把 TEAM_MODE=im_group。"
        )
    return requested


def _detect_team_mode(payload) -> str:
    """从 dag_definition["team"] 的字段里识别模式（兼容历史任务）。"""
    text = str(payload or "").strip().lower().replace("_", "-")
    if "im-group" in text or text == "ioa":
        return TEAM_MODE_IOA
    return TEAM_MODE_CENTRAL


def team_mode_of_task(task) -> str:
    """读任务创建时固化的分工模式；无记录的历史任务按 central（主线）处理。"""
    dag = getattr(task, "dag_definition", None)
    team = dag.get("team") if isinstance(dag, dict) else None
    if isinstance(team, dict):
        for key in ("mode", "market", "protocol"):
            value = team.get(key)
            if value:
                return _detect_team_mode(value)
    return TEAM_MODE_CENTRAL


def team_mode_of_subtask(subtask) -> str | None:
    """读子任务创建时固化的分工模式；旧数据没有该字段时返回 None。"""
    data = getattr(subtask, "input_data", None)
    if not isinstance(data, dict):
        return None
    value = data.get("team_mode")
    if not str(value or "").strip():
        return None
    return normalize_team_mode(value)


def _capability_tokens(agent) -> set[str]:
    """抽取 Agent 的能力词（类型 + capabilities 里的 name/tags）。"""
    tokens: set[str] = {normalize_agent_type(getattr(agent, "type", ""))}
    caps = getattr(agent, "capabilities", None) or []
    for item in caps if isinstance(caps, list) else []:
        if isinstance(item, str):
            tokens.add(normalize_agent_type(item))
            continue
        if not isinstance(item, dict):
            continue
        for key in ("name", "type", "skill"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                tokens.add(normalize_agent_type(value))
        for tag in item.get("tags") or []:
            if isinstance(tag, str) and tag.strip():
                tokens.add(normalize_agent_type(tag))
    tokens.discard("")
    return tokens


def _description_tokens(text: str) -> set[str]:
    """从描述里抽取英文能力词；中文描述不产生词，交给类型匹配兜底。"""
    return {token for token in _TOKEN_RE.findall(str(text or "").lower()) if len(token) >= 3}


def fit_of(node, agent) -> tuple[float, float]:
    """返回 (类型匹配度, 能力匹配度)。"""
    node_type = normalize_agent_type(getattr(node, "agent_type", ""))
    agent_type = normalize_agent_type(getattr(agent, "type", ""))
    if node_type == agent_type:
        return 1.0, 1.0

    provide = _capability_tokens(agent)
    if node_type in provide:
        # Agent 明确声明了节点所需能力（如 doc Agent 声明 code/refactor）
        return 0.0, CAPABILITY_MATCH_MAX

    need = _description_tokens(getattr(node, "description", ""))
    if not need:
        return 0.0, 0.0
    overlap = len(need & provide) / len(need)
    return 0.0, round(CAPABILITY_MATCH_MAX * overlap, 4)


@dataclass
class Bid:
    agent_id: str
    agent_name: str
    agent_type: str
    score: float
    semantic: float
    type_match: float
    capability_match: float
    load: int
    success_rate: float | None = None
    selected: bool = False

    def to_dict(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "agent_type": self.agent_type,
            "score": round(self.score, 4),
            "semantic": round(self.semantic, 4),
            "type_match": round(self.type_match, 4),
            "capability_match": round(self.capability_match, 4),
            "load": self.load,
            "success_rate": self.success_rate,
            "selected": self.selected,
        }


@dataclass
class NodeAward:
    node_id: str
    requested_type: str
    description: str
    selected_agent_id: str | None = None
    selected_agent_type: str | None = None
    selected_score: float = 0.0
    rationale: str = ""
    bids: list[Bid] = field(default_factory=list)

    def selected_bid(self) -> Bid | None:
        for bid in self.bids:
            if bid.selected:
                return bid
        return None

    def summary(self, max_bids: int = 3) -> dict:
        return {
            "node_id": self.node_id,
            "requested_type": self.requested_type,
            "selected_agent_id": self.selected_agent_id,
            "selected_agent_type": self.selected_agent_type,
            "selected_score": round(self.selected_score, 4),
            "rationale": self.rationale,
            "bids": [bid.to_dict() for bid in self.bids[:max_bids]],
        }


def _rationale(bid: Bid) -> str:
    rate = f"{bid.success_rate:.2f}" if bid.success_rate is not None else "n/a"
    if bid.type_match >= 1.0:
        return (
            f"同类型 Agent {bid.agent_name} 以投标分 {bid.score:.3f} 中标"
            f"（语义 {bid.semantic:.2f}、负载 {bid.load}、成功率 {rate}）"
        )
    return (
        f"同类型 Agent 不可用或投标更低；{bid.agent_name}（类型 {bid.agent_type}）"
        f"凭能力匹配 {bid.capability_match:.2f} 跨类型中标，投标分 {bid.score:.3f}"
    )


def form_team(
    nodes: list,
    agents: list,
    semantic_scores: dict[str, dict[str, float]] | None = None,
    running_counts: dict[str, int] | None = None,
    success_rates: dict[str, float] | None = None,
    now: datetime | None = None,
) -> list[NodeAward]:
    """为每个节点发起能力征集并授标。

    semantic_scores: {node_id: {agent_id: 语义分}}。缺省 0.3（与旧调度口径一致）。
    每个节点独立授标，不跨节点预留 Agent：同一 Agent 连续承接多个节点是
    合法的，执行引擎会按锁串行化，不能因为"后面还有节点"把活推给不合适的
    Agent。
    """
    semantic_scores = semantic_scores or {}
    success_rates = success_rates or {}
    awards: list[NodeAward] = []

    for node in nodes:
        node_id = str(getattr(node, "node_id", ""))
        requested_type = str(getattr(node, "agent_type", ""))
        award = NodeAward(
            node_id=node_id,
            requested_type=requested_type,
            description=str(getattr(node, "description", "")),
        )
        node_semantic = semantic_scores.get(node_id, {})
        bids: list[Bid] = []
        for agent in agents:
            semantic = float(node_semantic.get(agent.id, 0.3))
            type_match, capability_match = fit_of(node, agent)
            fit = type_match if type_match > 0 else capability_match
            base = score_agent(
                agent,
                semantic,
                running_counts,
                now=now,
                success_rates=success_rates,
            )
            bids.append(
                Bid(
                    agent_id=agent.id,
                    agent_name=getattr(agent, "name", agent.id),
                    agent_type=str(getattr(agent, "type", "")),
                    score=FIT_WEIGHT * fit + BASE_WEIGHT * base,
                    semantic=semantic,
                    type_match=type_match,
                    capability_match=capability_match,
                    load=load_of(agent, running_counts),
                    success_rate=success_rates.get(agent.id),
                )
            )

        # 无类型匹配也无能力依据的候选不参与授标，避免"随便找个人顶上"
        bids = [bid for bid in bids if bid.type_match > 0 or bid.capability_match > 0]
        bids.sort(key=lambda bid: (-bid.score, bid.agent_id))
        award.bids = bids

        if not bids:
            award.rationale = "无在线 Agent 兼具该节点所需类型/能力，节点保持未绑定（执行时回退到直接 LLM 调用）"
        else:
            winner = bids[0]
            winner.selected = True
            award.selected_agent_id = winner.agent_id
            award.selected_agent_type = winner.agent_type
            award.selected_score = winner.score
            award.rationale = _rationale(winner)

        awards.append(award)

    return awards


def build_team_messages(
    task_id: str,
    awards: list[NodeAward],
    max_proposals: int = 3,
) -> list[dict]:
    """把组队过程转成可审计的 IoA 信封（CfP → PROPOSE → ACCEPT/REJECT）。"""
    session_id = f"team-{task_id}"
    envelopes: list[dict] = []

    for award in awards:
        cfp = create_envelope(
            sender_id=ORCHESTRATOR_ID,
            receiver_id=BROADCAST,
            session_id=session_id,
            performative=Performative.CALL_FOR_PROPOSALS,
            content={
                "node_id": award.node_id,
                "requested_type": award.requested_type,
                "description": award.description,
                "candidate_count": len(award.bids),
            },
        )
        envelopes.append(cfp)

        proposals: dict[str, dict] = {}
        for bid in award.bids[:max_proposals]:
            proposal = create_envelope(
                sender_id=bid.agent_id,
                receiver_id=ORCHESTRATOR_ID,
                session_id=session_id,
                performative=Performative.PROPOSE,
                content=bid.to_dict(),
                in_reply_to=cfp["msg_id"],
            )
            proposals[bid.agent_id] = proposal
            envelopes.append(proposal)

        if award.selected_agent_id is None:
            continue

        selected_bid = award.selected_bid()
        envelopes.append(
            create_envelope(
                sender_id=ORCHESTRATOR_ID,
                receiver_id=award.selected_agent_id,
                session_id=session_id,
                performative=Performative.ACCEPT_PROPOSAL,
                content={
                    "node_id": award.node_id,
                    "requested_type": award.requested_type,
                    "bid": selected_bid.to_dict() if selected_bid else None,
                    "rationale": award.rationale,
                },
                in_reply_to=(proposals.get(award.selected_agent_id) or {}).get("msg_id"),
            )
        )
        for agent_id, proposal in proposals.items():
            if agent_id == award.selected_agent_id:
                continue
            envelopes.append(
                create_envelope(
                    sender_id=ORCHESTRATOR_ID,
                    receiver_id=agent_id,
                    session_id=session_id,
                    performative=Performative.REJECT_PROPOSAL,
                    content={
                        "node_id": award.node_id,
                        "awarded_to": award.selected_agent_id,
                        "score": round(award.selected_score, 4),
                    },
                    in_reply_to=proposal["msg_id"],
                )
            )

    return envelopes


def persist_team_messages(
    db,
    task_id: str,
    awards: list[NodeAward],
    max_proposals: int = 3,
) -> int:
    """把组队信封写入 messages 表（调用方负责 commit）。"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    envelopes = build_team_messages(task_id, awards, max_proposals=max_proposals)
    for envelope in envelopes:
        db.add(
            Message(
                id=str(uuid.uuid4()),
                msg_id=envelope["msg_id"],
                session_id=envelope["session_id"],
                sender_id=envelope["sender_id"],
                receiver_id=envelope["receiver_id"],
                performative=envelope["performative"],
                content=envelope["content"],
                in_reply_to=envelope.get("in_reply_to"),
                timestamp=now,
            )
        )
    return len(envelopes)
