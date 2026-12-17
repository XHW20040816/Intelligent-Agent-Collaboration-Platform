"""编排准入策略：把"什么时候值得多智能体"从口号变成一条可判定的规则。

策略来自三组实测，而不是设计直觉：

- 30 题 × 3 次重复的规划质量实验：编排与"同提示词单次调用"同为 87/90，
  配对差 0.000（95% CI [-0.067, +0.056]），成本却从 2.07 涨到 3.18 调用/成功任务。
  → 只要"好不好"仅由评审者的主观 rubric 判定，回路就没有可优化的信号。
- 项目级一致性缺陷注入 30 例：19/30 → 30/30（McNemar p=0.00098）。
- 自愈故障注入 200 次配对：88/200 → 191/200（p≈1.97e-31）。
  → 一旦任务具备**可验证信号**（编译、入口、依赖图、故障注入），回路立刻有正收益。

于是准入规则只有一条主干：**有可验证信号才编排；没有就想办法先造出信号**。
这条规则同时解释了消融实验里"多智能体不涨首轮质量"的负结果——那不是实现
失败，而是该负结果恰好落在"无验证信号"这一侧。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ACTIONS: tuple[str, ...] = ("single", "orchestrate", "verify_first")


@dataclass(frozen=True)
class PolicyParams:
    """策略参数：默认值全部取自 2026-12 的实测产物，可由报表脚本覆盖。"""

    # 有验证信号时，审查—修复回路的失败救回率：plan-audit 30 例里 19 例首轮不过、
    # 11 例全部被救回 → 11/11 = 1.0（口径是"受控缺陷注入"，不是真实模型质量实验）
    recovery_rate_verifiable: float = 1.0
    # 无验证信号时的救回率（规划质量实验：配对差 0.000，本口径按 0 记）
    recovery_rate_unverifiable: float = 0.0
    # 单次成功任务的模型调用数 vs 编排（实测 2.07 / 3.18）
    calls_single: float = 2.07
    calls_orchestrate: float = 3.18
    # 首轮通过率低于该阈值时才考虑编排（由实测口径给出，不拍脑袋取 0.5）
    first_pass_threshold: float = 0.95


@dataclass(frozen=True)
class Decision:
    action: str
    score: float
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "expected_gain": self.score, "reasons": self.reasons}


def expected_gain(
    verifiable: bool,
    predicted_first_pass: float,
    quality_weight: float = 1.0,
    cost_weight: float = 0.10,
    params: PolicyParams | None = None,
) -> float:
    """期望净收益：救回的失败任务带来的质量增益 − 多花的调用成本。

    质量增益按"质量权重 × 失败概率 × 救回率"计；成本按"调用差 × 成本权重"计。
    两项目前都用调用次数当货币单位，因为账本里金额与调用次数同向且后者更稳。
    """
    cfg = params or PolicyParams()
    recovery = cfg.recovery_rate_verifiable if verifiable else cfg.recovery_rate_unverifiable
    fail = max(0.0, min(1.0, 1.0 - float(predicted_first_pass)))
    benefit = quality_weight * fail * recovery
    extra = cost_weight * (cfg.calls_orchestrate - cfg.calls_single)
    return round(benefit - extra, 6)


def break_even_cost_weight(
    verifiable: bool,
    predicted_first_pass: float,
    quality_weight: float = 1.0,
    params: PolicyParams | None = None,
) -> float | None:
    """成本权重的盈亏平衡点：低于它编排才划算。

    这是准入策略里**唯一需要论文交代的数字**，而且是解出来的、不是调出来的：
        w_c < 质量权重 × 失败概率 × 救回率 / 多花的调用数
    返回 None 表示救回率为 0（没有可验证信号）——此时无论成本多便宜都不划算。
    """
    cfg = params or PolicyParams()
    recovery = cfg.recovery_rate_verifiable if verifiable else cfg.recovery_rate_unverifiable
    fail = max(0.0, min(1.0, 1.0 - float(predicted_first_pass)))
    extra = cfg.calls_orchestrate - cfg.calls_single
    if recovery <= 0 or extra <= 0:
        return None
    return round(quality_weight * fail * recovery / extra, 6)


def decide(
    verifiable: bool,
    predicted_first_pass: float,
    quality_weight: float = 1.0,
    cost_weight: float = 0.10,
    params: PolicyParams | None = None,
) -> Decision:
    """返回 single / orchestrate / verify_first 三选一，并给出可写进日志的理由。"""
    cfg = params or PolicyParams()
    gain = expected_gain(verifiable, predicted_first_pass, quality_weight, cost_weight, cfg)
    reasons: list[str] = []

    if not verifiable:
        reasons.append("无可验证信号：审查—修复没有可优化的目标，实测救回率为 0")
        if predicted_first_pass >= cfg.first_pass_threshold:
            reasons.append(f"首轮通过率 {predicted_first_pass:.2f} ≥ {cfg.first_pass_threshold:.2f}，编排只增加成本")
            return Decision("single", gain, reasons)
        reasons.append(f"首轮通过率 {predicted_first_pass:.2f} 偏低，但直接编排救不回来：应先补验收信号")
        return Decision("verify_first", gain, reasons)

    reasons.append("存在可验证信号（编译/入口/依赖图/故障注入），回路能把失败转成成功")
    threshold = break_even_cost_weight(verifiable, predicted_first_pass, quality_weight, cfg)
    if threshold is not None:
        reasons.append(f"成本权重盈亏平衡点 {threshold:.3f}（当前 {cost_weight:.3f}）")
    if gain > 0:
        reasons.append(f"期望净收益 {gain:+.3f} > 0")
        return Decision("orchestrate", gain, reasons)
    reasons.append(f"期望净收益 {gain:+.3f} ≤ 0：成本已盖过救回收益，降级为单次")
    return Decision("single", gain, reasons)
