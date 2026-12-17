"""任务分配离线对照基准：集中式合同网（central）vs IoA 自由协商（im_group）。

这是算法层面的确定性仿真，不调用 LLM、不访问数据库与网络：
- 场景由固定随机种子生成，Agent 类型/能力、负载、历史成功率与语义分都可复现；
- central 直接调用生产实现 team_formation.form_team（CfP → 投标 → 授标）；
- im_group 用生产实现的发言解析/认领合并/草案/共识函数模拟三轮协商
  （自评 → 让出 → 确认），未认领节点按生产逻辑回退到 form_team；
- 指标只衡量"分工结果与协商成本"，不代表真实代码生成质量。

用法（在 iacp/backend 下）：
    .\\venv\\Scripts\\python.exe ..\\scripts\\team_allocation_benchmark.py
    .\\venv\\Scripts\\python.exe ..\\scripts\\team_allocation_benchmark.py --seed 20261209 --per-family 10
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.core.group_negotiation import (  # noqa: E402
    apply_utterance,
    consensus_of,
    draft_assignment,
    parse_speak,
)
from app.core.team_formation import (  # noqa: E402
    build_team_messages,
    fit_of,
    form_team,
    normalize_agent_type,
)

AGENT_TYPES = ("code", "test", "review", "doc", "plan")
FAMILIES = ("balanced", "capability", "scarce", "skewed")
# 语义信号关掉时的中性分：与 form_team 缺省 0.3 一致（见 team_formation 文档）
SEMANTIC_NEUTRAL = 0.3


def _agent(rng, index, agent_type, *, capabilities=None, busy=False):
    return SimpleNamespace(
        id=f"a{index}",
        name=f"{agent_type.title()}Agent-{index}",
        type=f"{agent_type}_agent",
        capabilities=capabilities or [],
        status="busy" if busy else "online",
        last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=rng.randint(1, 20)),
    )


def _node(node_id, agent_type):
    return SimpleNamespace(
        node_id=node_id,
        agent_type=f"{agent_type}_agent",
        description=f"完成 {agent_type} 相关的工程任务",
    )


def _semantic_scores(rng, agents, nodes, family):
    """生成节点-智能体语义相关度；同类型/能力声明者获得更高基础分。"""
    scores: dict[str, dict[str, float]] = {}
    for node in nodes:
        row = {}
        node_type = normalize_agent_type(node.agent_type)
        for agent in agents:
            agent_type = normalize_agent_type(agent.type)
            base = 0.42 if node_type == agent_type else 0.28
            caps = {
                normalize_agent_type(c.get("name") if isinstance(c, dict) else c)
                for c in (agent.capabilities or [])
            }
            if node_type in caps:
                base = max(base, 0.36 if family == "capability" else 0.32)
            row[agent.id] = round(max(0.05, min(0.98, base + rng.uniform(-0.10, 0.12))), 4)
        scores[node.node_id] = row
    return scores


def load_measured_rates(path: str) -> dict:
    """读取"按类型实测成功率"（替代仿真设定值）。

    期望质量 = 匹配度 × 成功率，其中成功率默认是场景生成器的随机设定值
    （0.55~0.96），这正是"指标是设定值"的出处。给了本文件后，成功率改为
    实测成功率（按 agent 类型），匹配度仍是规则定义——因此结论里必须写清：
    **只有成功率那半截是实测，匹配度仍是规则口径**。

    文件格式（宽松兼容）：
      {"by_type": {"code": 0.92, ...}, "source": "...", "sample": 123}
      或直接 {"code": 0.92, ...}
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data.get("by_type") if isinstance(data.get("by_type"), dict) else data
    rates: dict[str, float] = {}
    for key, value in (rows or {}).items():
        agent_type = str(key).strip().lower()
        if agent_type not in AGENT_TYPES:
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        rates[agent_type] = max(0.0, min(1.0, rate))
    meta = {
        "path": path,
        "source": str(data.get("source") or "") if isinstance(data, dict) else "",
        "sample": data.get("sample") if isinstance(data, dict) else None,
        "by_type": rates,
    }
    return meta


def _make_scenario(rng, family, index, measured=None):
    if family == "balanced":
        n_agents, n_nodes = 8, 6
        types = [AGENT_TYPES[i % len(AGENT_TYPES)] for i in range(n_agents)]
    elif family == "capability":
        n_agents, n_nodes = 9, 7
        types = [AGENT_TYPES[i % len(AGENT_TYPES)] for i in range(n_agents)]
    elif family == "scarce":
        n_agents, n_nodes = 7, 8
        types = [rng.choice(("code", "code", "test", "doc")) for _ in range(n_agents)]
    else:  # skewed
        n_agents, n_nodes = 10, 8
        types = [AGENT_TYPES[i % len(AGENT_TYPES)] for i in range(n_agents)]

    agents = []
    for i, agent_type in enumerate(types):
        caps = []
        if family == "capability" and rng.random() < 0.55:
            caps = [{"name": rng.choice(AGENT_TYPES), "tags": [rng.choice(AGENT_TYPES)]}]
        busy = family == "skewed" and rng.random() < 0.35
        agents.append(_agent(rng, i, agent_type, capabilities=caps, busy=busy))

    node_types = [rng.choice(AGENT_TYPES) for _ in range(n_nodes)]
    if family == "scarce":
        # 故意让 test/doc 需求多于同类型供给，观察跨类型/CfP 回退
        node_types = ["test", "test", "doc", "doc", "code", "code", "review", "plan"][:n_nodes]
    if family == "capability":
        # 部分节点需要的能力没有同类型 Agent，但有人声明了该能力
        node_types[0] = "review"
        node_types[1] = "test"
    nodes = [_node(f"n{j}", t) for j, t in enumerate(node_types)]
    semantic = _semantic_scores(rng, agents, nodes, family)
    by_type = (measured or {}).get("by_type") or {}
    rates = {}
    for a in agents:
        agent_type = normalize_agent_type(a.type)
        measured_rate = by_type.get(agent_type)
        if measured_rate is None:
            # 该类型没有实测值：退回仿真设定值，并在结果里记"部分实测"
            rates[a.id] = round(rng.uniform(0.55, 0.96), 4)
        else:
            # 同一类型的多个 Agent 保留一点个体差异（±0.03），
            # 否则同类型 Agent 的成功率完全一样，组队实验会失去分化
            rates[a.id] = round(max(0.05, min(0.99, measured_rate + rng.uniform(-0.03, 0.03))), 4)
    running = {a.id: 2 if a.status == "busy" else 0 for a in agents}
    return {
        "scenario_id": f"{family}-{index:02d}",
        "family": family,
        "agents": agents,
        "nodes": nodes,
        "semantic": semantic,
        "rates": rates,
        "running": running,
    }


def _load_stats(assignments: dict[str, str | None], agents: list) -> float:
    counts = [0] * len(agents)
    index = {a.id: i for i, a in enumerate(agents)}
    for agent_id in assignments.values():
        if agent_id in index:
            counts[index[agent_id]] += 1
    return round(statistics.pstdev(counts), 4) if counts else 0.0


def _quality(assignments: dict[str, str | None], nodes: list, agents: list, rates: dict) -> float:
    by_id = {a.id: a for a in agents}
    by_node = {n.node_id: n for n in nodes}
    values = []
    for node_id, agent_id in assignments.items():
        agent = by_id.get(agent_id)
        node = by_node.get(node_id)
        if agent is None or node is None:
            continue
        type_match, capability_match = fit_of(node, agent)
        fit = type_match if type_match > 0 else capability_match
        values.append(fit * float(rates.get(agent.id, 0.75)))
    return round(statistics.mean(values), 4) if values else 0.0


def run_central(scenario, semantic: bool = True):
    agents, nodes = scenario["agents"], scenario["nodes"]
    awards = form_team(
        nodes,
        agents,
        semantic_scores=scenario["semantic"] if semantic else None,
        running_counts=scenario["running"],
        success_rates=scenario["rates"],
    )
    assignments = {a.node_id: a.selected_agent_id for a in awards if a.selected_agent_id}
    type_hits = 0
    for award in awards:
        if not award.selected_agent_id:
            continue
        if normalize_agent_type(award.selected_agent_type) == normalize_agent_type(
            award.requested_type
        ):
            type_hits += 1
    assigned = max(1, len(assignments))
    return {
        "coverage": round(len(assignments) / max(1, len(nodes)), 4),
        "type_match_rate": round(type_hits / assigned, 4),
        "cross_type_rate": round(1 - type_hits / assigned, 4),
        "expected_quality": _quality(assignments, nodes, agents, scenario["rates"]),
        "load_std": _load_stats(assignments, agents),
        "llm_calls": 0,
        "message_count": len(build_team_messages("sim", awards)),
        "negotiated_rate": 0.0,
        "fallback_rate": 0.0,
        "contested_rate": 0.0,
        "consensus": "full",
        "assignments": assignments,
    }


def _semantic_value(scenario, node_id, agent_id, semantic: bool) -> float:
    """语义关掉时统一给中性分（0.3），与生产 `form_team` 缺省口径一致。

    这样"语义 off"测的是"没有语义信号时的默认行为"，而不是随便换个常数；
    两侧都不带语义时，差距才只归因于语义信号本身。
    """
    if not semantic:
        return SEMANTIC_NEUTRAL
    return float(scenario["semantic"].get(node_id, {}).get(agent_id, SEMANTIC_NEUTRAL))


def _claim_confidence(rng, node, agent, semantic, rates):
    type_match, capability_match = fit_of(node, agent)
    fit = type_match if type_match > 0 else capability_match
    if fit <= 0:
        return 0.0
    load = 1 if getattr(agent, "status", "") == "busy" else 0
    base = 0.46 * fit + 0.28 * float(semantic) + 0.18 * float(rates.get(agent.id, 0.75))
    base -= 0.06 * load
    # 自评噪声：模拟 Agent 对自己能力的判断偏差，避免与集中式打分完全同构
    return round(max(0.0, min(0.99, base + rng.uniform(-0.12, 0.12))), 4)


def run_ioa(scenario, rng, semantic: bool = True):
    agents, nodes = scenario["agents"], scenario["nodes"]
    allowed = {n.node_id for n in nodes}
    meta = {
        a.id: {
            "load": 1 if getattr(a, "status", "") == "busy" else 0,
            "success_rate": scenario["rates"].get(a.id),
        }
        for a in agents
    }
    claims: dict[str, list] = {}
    joined: set[str] = set()
    llm_calls = 0
    message_count = 1  # 发议题

    # 第 1 轮：自评 + 认领（每个 Agent 最多认领 2 个最匹配节点）
    candidates = []
    for agent in agents:
        scored = []
        for node in nodes:
            conf = _claim_confidence(
                rng,
                node,
                agent,
                _semantic_value(scenario, node.node_id, agent.id, semantic),
                scenario["rates"],
            )
            if conf > 0.52:
                scored.append((conf, node.node_id))
        scored.sort(reverse=True)
        chosen = scored[:2]
        raw = {
            "action": "join" if chosen else "decline",
            "text": "我可以承担这些节点" if chosen else "本轮不认领",
            "claims": [{"node_id": nid, "confidence": c} for c, nid in chosen],
        }
        utt = parse_speak(raw, agent.id, allowed, round_no=1)
        candidates.append(utt)
        llm_calls += 1
        message_count += 1
        if chosen:
            joined.add(agent.id)
        apply_utterance(claims, utt)

    # 让出前记录争议：同一节点被多人认领，才是"自由协商"真正要处理的情况
    initial_contested = sum(1 for items in claims.values() if len(items) > 1)

    # 第 2 轮：协商让出——争议节点上信心较低者让出（模拟成员自行协调）
    for node_id, items in list(claims.items()):
        if len(items) <= 1:
            continue
        ranked = sorted(items, key=lambda c: (-c.confidence, c.agent_id))
        for loser in ranked[1:]:
            utt = parse_speak(
                {"action": "propose", "yields": [node_id], "text": "我让出该节点"},
                loser.agent_id,
                allowed,
                round_no=2,
            )
            apply_utterance(claims, utt)
            llm_calls += 1
            message_count += 1

    # 第 3 轮：确认草案
    draft = draft_assignment(claims, meta)
    confirmed = {a.agent_id for a in draft.values()}
    llm_calls += len(confirmed)
    message_count += 1 + len(confirmed)  # commit + confirm

    assignments: dict[str, str | None] = {
        node_id: assignment.agent_id for node_id, assignment in draft.items()
    }
    negotiated_nodes = set(assignments)
    fallback_nodes = [n.node_id for n in nodes if n.node_id not in assignments]
    if fallback_nodes:
        fallback_awards = form_team(
            [n for n in nodes if n.node_id in fallback_nodes],
            agents,
            semantic_scores=scenario["semantic"] if semantic else None,
            running_counts=scenario["running"],
            success_rates=scenario["rates"],
        )
        for award in fallback_awards:
            if award.selected_agent_id:
                assignments[award.node_id] = award.selected_agent_id
        message_count += len(build_team_messages("sim-fallback", fallback_awards))

    type_hits = 0
    by_id = {a.id: a for a in agents}
    by_node = {n.node_id: n for n in nodes}
    for node_id, agent_id in assignments.items():
        agent = by_id.get(agent_id)
        node = by_node.get(node_id)
        if agent is not None and node is not None:
            if normalize_agent_type(agent.type) == normalize_agent_type(node.agent_type):
                type_hits += 1
    assigned = max(1, len(assignments))
    return {
        "coverage": round(len(assignments) / max(1, len(nodes)), 4),
        "type_match_rate": round(type_hits / assigned, 4),
        "cross_type_rate": round(1 - type_hits / assigned, 4),
        "expected_quality": _quality(assignments, nodes, agents, scenario["rates"]),
        "load_std": _load_stats(assignments, agents),
        "llm_calls": llm_calls,
        "message_count": message_count,
        "negotiated_rate": round(len(negotiated_nodes) / max(1, len(nodes)), 4),
        "fallback_rate": round(len(fallback_nodes) / max(1, len(nodes)), 4),
        "contested_rate": round(initial_contested / max(1, len(nodes)), 4),
        "consensus": consensus_of(draft, confirmed),
        "assignments": assignments,
    }


def _type_agreement(scenario) -> float:
    """语义分 argmax 与类型/能力 fit argmax 的重合率。

    这是语义开关的**自诊断**：重合率高说明"语义分"不过是类型匹配的加噪版本，
    此时 on/off 差值只能测到噪声稀释，不能当作"语义授标的价值"；要证明价值，
    语义必须携带类型/能力之外的信息（例如业务域亲和），或改用真实描述向量。
    """
    agents, nodes, sem = scenario["agents"], scenario["nodes"], scenario["semantic"]
    hits = total = 0
    for node in nodes:
        row = sem.get(node.node_id, {})
        if not row:
            continue
        total += 1
        sem_top = max(row, key=lambda k: row[k])
        fit_top = max(
            (a for a in agents if a.id in row),
            key=lambda a: max(fit_of(node, a)),
            default=None,
        )
        if fit_top is not None and fit_top.id == sem_top:
            hits += 1
    return round(hits / total, 4) if total else 0.0


def _mean(values):
    return round(statistics.mean(values), 4) if values else None


def _bootstrap_ci(values, rng, rounds=5000):
    if not values:
        return [None, None]
    means = []
    n = len(values)
    for _ in range(rounds):
        means.append(statistics.mean(values[rng.randrange(n)] for _ in range(n)))
    means.sort()
    return [round(means[int(0.025 * rounds)], 4), round(means[int(0.975 * rounds) - 1], 4)]


def _run_pass(seed: int, per_family: int, semantic: bool, measured=None):
    """用给定种子跑完整一轮，返回 (rows, rng)。

    `semantic=False` 时两侧都不传语义分（走生产缺省 0.3）。两次 pass 用**同一个
    种子**：`run_ioa` 里随机数的消耗只取决于 (agent, node) 的 fit 是否为 0，
    与语义无关，所以两轮的场景与自评噪声完全对齐，差值只来自语义信号本身。
    rng 一并返回，是为了让 CI 自助重采样的随机状态与旧版保持一致。
    """
    rng = random.Random(seed)
    rows = []
    for family in FAMILIES:
        for i in range(1, per_family + 1):
            scenario = _make_scenario(rng, family, i, measured=measured)
            central = run_central(scenario, semantic=semantic)
            ioa = run_ioa(scenario, rng, semantic=semantic)
            row = {
                "scenario_id": scenario["scenario_id"],
                "family": family,
                "nodes": len(scenario["nodes"]),
                "agents": len(scenario["agents"]),
                "central": central,
                "ioa": ioa,
            }
            if semantic:
                # 只在语义臂上算自诊断，off 臂没有语义可比
                row["semantic_type_agreement"] = _type_agreement(scenario)
            rows.append(row)
    return rows, rng


def _summarize(rows, rng) -> dict:
    metric_keys = (
        "coverage",
        "type_match_rate",
        "cross_type_rate",
        "expected_quality",
        "load_std",
        "llm_calls",
        "message_count",
        "negotiated_rate",
        "fallback_rate",
        "contested_rate",
    )
    summary = {}
    for family in (*FAMILIES, "all"):
        subset = rows if family == "all" else [r for r in rows if r["family"] == family]
        entry = {"scenarios": len(subset), "central": {}, "ioa": {}, "paired_delta": {}}
        for key in metric_keys:
            c = [r["central"][key] for r in subset]
            i = [r["ioa"][key] for r in subset]
            entry["central"][key] = _mean(c)
            entry["ioa"][key] = _mean(i)
            deltas = [x - y for x, y in zip(c, i, strict=False)]
            entry["paired_delta"][key] = {
                "mean": _mean(deltas),
                "ci95": _bootstrap_ci(deltas, rng),
            }
        summary[family] = entry
    return summary


_SEMANTIC_METRICS = ("expected_quality", "type_match_rate", "cross_type_rate", "coverage", "load_std")


def _semantic_ablation(rows_on, rows_off, seed: int) -> dict:
    """语义信号开/关的配对差：同一场景、同一随机噪声，只切换语义输入。

    结论要能区分两种情形：差值为正且 CI 不含 0 → 语义授标有实际作用；
    差值 CI 含 0 → 语义信号在该场景族下不改变分工结果，此时正确的说法是
    "类型/能力匹配已足以定稿"，而不是"语义授标没用"。
    """
    rng = random.Random(f"{seed}:semantic-ablation")
    by_id_off = {r["scenario_id"]: r for r in rows_off}
    out = {}
    for arm in ("central", "ioa"):
        deltas: dict[str, dict] = {}
        for key in _SEMANTIC_METRICS:
            values = [
                r[arm][key] - by_id_off[r["scenario_id"]][arm][key]
                for r in rows_on
                if r["scenario_id"] in by_id_off
            ]
            deltas[key] = {"mean": _mean(values), "ci95": _bootstrap_ci(values, rng)}
        out[arm] = deltas
    agreement = _mean([r.get("semantic_type_agreement", 0.0) for r in rows_on])
    quality = out["central"]["expected_quality"]
    lo, hi = quality["ci95"]
    if lo is not None and hi is not None and hi < 0:
        verdict = (
            f"语义开反而更差（Δ={quality['mean']}，95% CI {quality['ci95']} 全负）："
            f"语义分与类型/能力最高分的重合率仅 {agreement:.0%}，说明它在本仿真里"
            "是「类型匹配 + 噪声」，会把选人拉向 fit 更差的 Agent。"
            "这条结论**不能**外推成「生产里的语义授标有害」——生产侧语义来自任务文本"
            "与 Agent 能力描述的向量相似度，携带类型之外的信息，本仿真的语义分不含这类信息。"
        )
    elif lo is not None and lo > 0:
        verdict = (
            f"语义开显著更好（Δ={quality['mean']}，95% CI {quality['ci95']}）："
            f"重合率 {agreement:.0%}，两个信号分歧够大，差值可视为语义增量。"
        )
    else:
        verdict = (
            f"差值不显著（Δ={quality['mean']}，95% CI {quality['ci95']} 含 0）："
            f"语义信号（与类型匹配重合率 {agreement:.0%}）未改变平均分工质量。"
        )
    return {
        "paired_scenarios": len(rows_on),
        "semantic_type_agreement": agreement,
        "on_minus_off": out,
        "interpretation": verdict,
        "note": (
            "on−off 的配对差；CI 不含 0 才说明语义信号真的改变了分工结果。"
            "两个臂都对比：central 直接用量化打分，ioa 里语义只影响自评置信度。"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="central vs im_group 任务分配离线对照基准")
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--per-family", type=int, default=10, help="每个场景族的场景数")
    parser.add_argument(
        "--semantic",
        choices=("on", "off", "both"),
        default="on",
        help="语义信号开关：on=带语义分（默认，与历史结果口径一致）；"
        "off=两侧都用中性分；both=跑两遍并给配对差",
    )
    parser.add_argument(
        "--rates-from",
        default="",
        help=(
            "可选：按 agent 类型实测成功率的 JSON（把期望质量里的成功率从"
            "仿真设定值换成实测值；匹配度仍是规则口径）。不给则全仿真"
        ),
    )
    parser.add_argument("--out", default="", help="可选：结果 JSON 输出路径")
    args = parser.parse_args()

    run_on = args.semantic in ("on", "both")
    run_off = args.semantic in ("off", "both")

    measured = load_measured_rates(args.rates_from) if args.rates_from else None
    rates_source: dict = {
        "mode": "measured" if measured else "simulated",
        "path": args.rates_from if measured else "",
        "source": (measured or {}).get("source", ""),
        "sample": (measured or {}).get("sample"),
        "by_type": (measured or {}).get("by_type", {}),
        "note": (
            "期望质量 = 匹配度 × 成功率。给了 --rates-from 时成功率那半截是实测值，"
            "匹配度仍是规则定义（同类型=1、能力声明者次之）；没给的类型退回仿真设定值。"
            "不要把整列当成线上统计。"
        ),
    }

    rows = []
    summary = {}
    if run_on:
        rows, rng_on = _run_pass(
            args.seed, args.per_family, semantic=True, measured=measured
        )
        summary = _summarize(rows, rng_on)

    result: dict = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "seed": args.seed,
        "per_family": args.per_family,
        "scenario_count": len(rows),
        "semantic_mode": args.semantic,
        "rates_source": rates_source,
        "summary": summary,
        "rows": rows,
    }

    if run_off:
        rows_off, rng_off = _run_pass(
            args.seed, args.per_family, semantic=False, measured=measured
        )
        if run_on:
            # both：主表仍以带语义的口径为准，另附对照表与配对差
            result["summary_no_semantic"] = _summarize(rows_off, rng_off)
            result["semantic_ablation"] = _semantic_ablation(rows, rows_off, args.seed)
        else:
            result["summary"] = _summarize(rows_off, rng_off)
            result["rows"] = rows_off
            result["scenario_count"] = len(rows_off)

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    payload = {k: v for k, v in result.items() if k != "rows"}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
