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


def _make_scenario(rng, family, index):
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
    rates = {a.id: round(rng.uniform(0.55, 0.96), 4) for a in agents}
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


def run_central(scenario):
    agents, nodes = scenario["agents"], scenario["nodes"]
    awards = form_team(
        nodes,
        agents,
        semantic_scores=scenario["semantic"],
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


def run_ioa(scenario, rng):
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
                rng, node, agent, scenario["semantic"][node.node_id][agent.id], scenario["rates"]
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
            semantic_scores=scenario["semantic"],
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


def main() -> int:
    parser = argparse.ArgumentParser(description="central vs im_group 任务分配离线对照基准")
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--per-family", type=int, default=10, help="每个场景族的场景数")
    parser.add_argument("--out", default="", help="可选：结果 JSON 输出路径")
    args = parser.parse_args()

    rng = random.Random(args.seed)
    rows = []
    for family in FAMILIES:
        for i in range(1, args.per_family + 1):
            scenario = _make_scenario(rng, family, i)
            central = run_central(scenario)
            ioa = run_ioa(scenario, rng)
            rows.append(
                {
                    "scenario_id": scenario["scenario_id"],
                    "family": family,
                    "nodes": len(scenario["nodes"]),
                    "agents": len(scenario["agents"]),
                    "central": central,
                    "ioa": ioa,
                }
            )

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
            deltas = [x - y for x, y in zip(c, i)]
            entry["paired_delta"][key] = {
                "mean": _mean(deltas),
                "ci95": _bootstrap_ci(deltas, rng),
            }
        summary[family] = entry

    result = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "seed": args.seed,
        "per_family": args.per_family,
        "scenario_count": len(rows),
        "summary": summary,
        "rows": rows,
    }
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
