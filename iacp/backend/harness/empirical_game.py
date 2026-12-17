"""经验博弈分析：在实测收益表上做支配性、最佳响应与 ε-纳什检验。

为什么不是解析博弈：LLM 协同的收益没有闭式表达（质量对"多开一个审查者"的
边际贡献取决于提示词、模型与任务，测出来甚至是 0），硬写一个收益函数再求
纳什，只是把假设当结论。这里采用经验博弈分析（empirical game-theoretic
analysis）的标准做法——用实测收益构造博弈表，在表上求最佳响应，并**用置信
区间宽度当 ε**，只说"实测意义下的 ε-纳什"，不宣称得到理论均衡。

术语对齐论文：
    策略画像 profile = 一组角色动作的组合，例如
        {"planner": "rubric", "review": "off", "repair": "off"}
    收益向量 vector   = payoff.PayoffVector 的五个分量
    加权收益 u(w)     = 质量 + 恢复 + 稳定 − 成本 − 时延（权重可扫）
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.pro.payoff import COMPONENTS, COST_COMPONENTS, DEFAULT_WEIGHTS, PayoffVector


@dataclass(frozen=True)
class Profile:
    """一个策略画像：角色动作组合 + 收益向量 + 样本量。

    ``vector`` 是**进博弈用**的向量（成本/时延已按批次最大值归一化，否则"秒"
    会把质量彻底压死）；``raw`` 是**给人看**的原始量纲（调用次数、秒）。两者分开，
    避免"表里 3.18 次调用、算式里却是 3.18 分"这种对不上的账。
    """

    name: str
    actions: Mapping[str, str]
    vector: PayoffVector
    samples: int = 0
    raw: PayoffVector | None = None

    def payoff(self, weights: Mapping[str, float] | None = None) -> float:
        return self.vector.weighted(weights)


def _coefficient(name: str, vector: PayoffVector) -> float:
    """分量对加权收益的系数：代价型取负，其余取正。"""
    value = float(getattr(vector, name))
    return -value if name in COST_COMPONENTS else value


def dominance(left: PayoffVector, right: PayoffVector, weights: Mapping[str, float] | None = None) -> str | None:
    """返回 ``"strict"`` / ``"weak"`` / ``None``。

    强支配：所有分量不劣，且至少一个分量严格更优（与权重无关的偏序）。
    弱支配：加权收益更高、但存在分量更差——只有在给定权重下才成立，必须
    在论文里连权重一起报告，否则换一组权重结论就翻。
    """
    better = worse = False
    for name in COMPONENTS:
        a, b = float(getattr(left, name)), float(getattr(right, name))
        sign = -1.0 if name in COST_COMPONENTS else 1.0
        if sign * a > sign * b:
            better = True
        elif sign * a < sign * b:
            worse = True
    if better and not worse:
        return "strict"
    if not worse and not better:
        return "weak"  # 完全相同的收益向量：互为弱支配
    return None


def best_response(profiles: Iterable[Profile], weights: Mapping[str, float] | None = None) -> Profile:
    """加权收益最高的画像；同分时按样本量更大者优先（证据更硬）。"""
    rows = list(profiles)
    if not rows:
        raise ValueError("empty profile set")
    return max(rows, key=lambda item: (item.payoff(weights), item.samples))


def regret(profile: Profile, profiles: Iterable[Profile], weights: Mapping[str, float] | None = None) -> float:
    """后悔值：最佳响应的收益 − 该画像的收益（≥0 才有意义）。"""
    best = best_response(profiles, weights)
    return round(best.payoff(weights) - profile.payoff(weights), 6)


def epsilon_nash(
    profile: Profile,
    profiles: Iterable[Profile],
    epsilon: float,
    weights: Mapping[str, float] | None = None,
) -> tuple[bool, float]:
    """实测意义下的 ε-纳什：后悔值不超过 ε 即视为均衡。

    ε 不应随手取 0.05，而应取**收益差的置信区间半宽**——否则样本噪声会被
    读成"偏离均衡"。论文里写结论时必须把 ε 的来源一起写出来。
    """
    gap = regret(profile, profiles, weights)
    return gap <= epsilon + 1e-9, gap


def weight_threshold(
    left: PayoffVector,
    right: PayoffVector,
    component: str,
    base_weights: Mapping[str, float] | None = None,
) -> float | None:
    """两个画像在某一分量权重上的临界值：超过它，最佳响应从 right 翻到 left。

    U(w) 对该权重是线性的，所以临界点可以直接解出来：
        base_left + w·k_left = base_right + w·k_right
    返回 None 表示该分量上两者系数相同（翻不动）。论文里这张"临界权重表"
    比一句"我们达到了纳什均衡"有用得多：它说明结论在什么成本观下成立。
    """
    if component not in COMPONENTS:
        raise ValueError(f"unknown component: {component}")
    table = dict(DEFAULT_WEIGHTS)
    table.update(dict(base_weights or {}))
    table[component] = 0.0
    base_left = left.weighted(table)
    base_right = right.weighted(table)
    k_left = _coefficient(component, left)
    k_right = _coefficient(component, right)
    denominator = k_left - k_right
    if abs(denominator) < 1e-12:
        return None
    return round((base_right - base_left) / denominator, 6)


def sensitivity(
    profiles: Iterable[Profile],
    component: str,
    grid: Iterable[float],
    base_weights: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """在给定网格上扫某一分量的权重，输出每个权重下的最佳响应。"""
    table = dict(base_weights or {})
    rows: list[dict[str, Any]] = []
    for value in grid:
        weights = dict(table)
        weights[component] = float(value)
        best = best_response(profiles, weights)
        rows.append(
            {
                "weight": round(float(value), 6),
                "best_response": best.name,
                "payoff": best.payoff(weights),
            }
        )
    return rows


def fictitious_play(
    payoff_table: Mapping[str, Mapping[str, float]],
    iterations: int = 200,
) -> dict[str, dict[str, float]]:
    """虚拟博弈求混合策略近似（n 人一般和博弈的常用近似）。

    ``payoff_table[profile][role]`` 是该画像下该角色的加权收益。返回每个角色
    的动作频率，用于回答"均衡是不是一个纯策略"——若频率集中在单一动作上，
    纯策略均衡成立；若分散，说明均衡是混合的，必须按混合策略落实现。
    """
    if not payoff_table:
        raise ValueError("empty payoff table")
    roles = sorted({role for row in payoff_table.values() for role in row})
    counts: dict[str, dict[str, float]] = {role: {} for role in roles}
    for _ in range(max(1, iterations)):
        for role in roles:
            totals: dict[str, float] = {}
            for name, row in payoff_table.items():
                action = name.split("|")[roles.index(role)] if "|" in name else name
                totals[action] = totals.get(action, 0.0) + float(row.get(role, 0.0))
            pick = max(totals, key=lambda key: totals[key])
            counts[role][pick] = counts[role].get(pick, 0.0) + 1.0
    result: dict[str, dict[str, float]] = {}
    for role in roles:
        total = sum(counts[role].values()) or 1.0
        result[role] = {action: round(value / total, 4) for action, value in sorted(counts[role].items())}
    return result


def nash_report(
    profiles: Iterable[Profile],
    epsilon: float,
    weights: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """一次性产出：最佳响应、各画像后悔值、谁是 ε-纳什、翻盘所需权重。

    "翻盘所需权重"是给答辩用的：如果要把结论推翻，得把某个分量的权重提到多少。
    提到 3.0 这种明显不合理的量级，就说明结论对该权重稳健；提不动（None）说明
    该分量在两者间没有差异，怎么调都翻不了。
    """
    rows = list(profiles)
    best = best_response(rows, weights)
    table = []
    for item in rows:
        ok, gap = epsilon_nash(item, rows, epsilon, weights)
        table.append(
            {
                "profile": item.name,
                "payoff": item.payoff(weights),
                "regret": gap,
                "epsilon_nash": ok,
                "samples": item.samples,
            }
        )
    flip: dict[str, dict[str, dict[str, float | None]]] = {}
    for other in rows:
        if other.name == best.name:
            continue
        per_component: dict[str, dict[str, float | None]] = {}
        for name in COMPONENTS:
            value = weight_threshold(best.vector, other.vector, name, weights)
            if value is None:
                continue
            # 权重超过临界值后谁更优：比较该分量系数
            winner = best.name if _coefficient(name, best.vector) > _coefficient(name, other.vector) else other.name
            per_component[name] = {"threshold": value, "winner_above": winner}
        flip[other.name] = per_component
    return {
        "best_response": best.name,
        "epsilon": epsilon,
        "profiles": table,
        "flip_weights": flip,
    }
