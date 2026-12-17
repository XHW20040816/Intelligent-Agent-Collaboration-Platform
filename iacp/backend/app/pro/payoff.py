"""五类收益的采集与核算：让"博弈"这个词第一次有数据可对。

设计依据：系统对"协同到底
赚了什么"只有一个标量——验收通过率。论文里写了"一般和博弈 / 纳什均衡"，
但代码里没有任何一处记录过"谁付出了多少成本、换回了多少质量"，理论部分因此无从核算。本模块把每次执行落成一条五维收益向量：

    quality   质量收益：验收是否通过（1/0）；批次内可换成 rubric 得分
    cost      成本代价：模型调用次数（金额另存 ``llm_usage_records``）
    latency   时延代价：墙钟秒数
    recovery  恢复增益：首轮不过、经审查—修复后通过（1/0）——回路的唯一增量
    stability 稳定收益：同一题多次重复的通过一致度（1 - 标准差），批次层可测

前三个是"每次执行都能测"的，``recovery`` 需要知道首轮结论，``stability``
需要同一题的多次重复，所以单次执行里 ``stability`` 记 0 并标注 ``stability_scope
= batch``——宁可留空，也不要在单点上伪造一个"稳定性"。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COMPONENTS: tuple[str, ...] = ("quality", "cost", "latency", "recovery", "stability")

# 示意权重：质量是主目标，恢复是回路的卖点，成本/时延是代价，稳定是二阶目标。
# 论文里必须说明权重来源，并做灵敏度（见 empirical_game.weight_threshold）。
DEFAULT_WEIGHTS: dict[str, float] = {
    "quality": 1.0,
    "cost": 0.25,
    "latency": 0.10,
    "recovery": 0.50,
    "stability": 0.20,
}

# 代价型分量：加权时取负号。
COST_COMPONENTS: frozenset[str] = frozenset({"cost", "latency"})


@dataclass(frozen=True)
class PayoffVector:
    """一次执行（或一个策略画像）的五维收益。

    ``recovery_defined=False`` 表示该画像根本没有审查—修复回路，恢复增益**未测**
    而不是 0——把它当 0 会让"单次调用"凭空得到一个"恢复率 0"的坏分数，属于
    用缺失值参与比较，答辩时一戳就破。
    """

    quality: float
    cost: float
    latency: float
    recovery: float = 0.0
    stability: float = 0.0
    recovery_defined: bool = True
    meta: dict[str, Any] = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in COMPONENTS}

    def weighted(self, weights: Mapping[str, float] | None = None) -> float:
        """加权标量收益：代价型分量取负，其余取正；未测的恢复项不参与加权。"""
        table = dict(DEFAULT_WEIGHTS)
        table.update(dict(weights or {}))
        total = 0.0
        for name in COMPONENTS:
            if name == "recovery" and not self.recovery_defined:
                continue
            value = float(getattr(self, name))
            weight = float(table.get(name, 0.0))
            total += -weight * value if name in COST_COMPONENTS else weight * value
        return round(total, 6)


def vector_from_run(record: Mapping[str, Any], repeat_std: float | None = None) -> PayoffVector:
    """从一次实验运行记录（``iacp/experiments/results/**`` 里的单个 JSON）算收益。

    这些字段是实验脚本真实落盘的：``accepted`` / ``first_pass`` / ``usage.model_calls``
    / ``duration_seconds``。缺字段一律按 0 处理并在 meta 里记 ``missing``，不猜。

    ``first_pass`` 只有带审查—修复回路的那一臂才落盘：单次调用臂里这个字段缺省为
    False，照搬会算出"恢复了 96.7%"这种假数。所以先判断该臂有没有回路
    （``backend`` 含 debate 或 ``rounds`` ≥ 1），没有就把恢复标为**未测**。
    """
    usage = record.get("usage") or {}
    accepted = bool(record.get("accepted"))
    first_pass = bool(record.get("first_pass"))
    backend = str(record.get("backend") or "")
    try:
        rounds = int(record.get("rounds") or 0)
    except (TypeError, ValueError):
        rounds = 0
    loop_expected = "debate" in backend or rounds >= 1
    missing = [key for key in ("accepted", "usage", "duration_seconds") if key not in record]
    return PayoffVector(
        quality=1.0 if accepted else 0.0,
        cost=float(usage.get("model_calls") or 0.0),
        latency=float(record.get("duration_seconds") or 0.0),
        # 只有"首轮不过 → 最终过"才算恢复；首轮就过的不给恢复加分，否则回路白拿功。
        recovery=1.0 if (loop_expected and accepted and not first_pass) else 0.0,
        # 稳定收益 = 1 - 同一题多次重复的通过标准差；单次运行测不出，记 0 并标注口径。
        stability=0.0 if repeat_std is None else round(max(0.0, 1.0 - float(repeat_std)), 6),
        recovery_defined=loop_expected,
        meta={
            "task_id": record.get("task_id"),
            "arm": record.get("arm"),
            "backend": backend,
            "missing": missing,
            "stability_scope": "batch" if repeat_std is None else "task",
        },
    )


def aggregate(vectors: Iterable[PayoffVector]) -> dict[str, float]:
    """画像级收益：各分量取均值（成本/时延为单次均值，便于跨画像比较）。"""
    rows = list(vectors)
    if not rows:
        return dict.fromkeys(COMPONENTS, 0.0)
    return {name: round(sum(getattr(v, name) for v in rows) / len(rows), 6) for name in COMPONENTS}


def normalize_batch(points: Iterable[Mapping[str, float]]) -> list[dict[str, float]]:
    """把成本/时延按批次最大值压到 0-1，质量类分量保持原值。

    不做 min-max：批次里若某画像成本恰好最低，min-max 会把它抬成 0 成本，
    等于凭空送出 1 分。用"除以最大"可保证只有最高成本者被压到 1。
    """
    rows = [dict(row) for row in points]
    for name in COST_COMPONENTS:
        peak = max((float(row.get(name, 0.0)) for row in rows), default=0.0)
        for row in rows:
            row[name] = round(float(row.get(name, 0.0)) / peak, 6) if peak > 0 else 0.0
    return rows


def ledger_path() -> Path | None:
    """运行期收益账本路径；未配置则返回 None（默认关闭，不改变既有行为）。"""
    raw = ""
    try:  # 优先用统一配置，取不到再退回环境变量
        from app.config import settings

        raw = str(getattr(settings, "payoff_ledger_path", "") or "")
    except Exception:  # pragma: no cover - 配置模块不可用不该阻断采集
        raw = ""
    raw = raw or os.getenv("PAYOFF_LEDGER_PATH", "")
    return Path(raw).expanduser() if raw.strip() else None


def append_ledger(path: Path | str, payload: Mapping[str, Any]) -> bool:
    """追加一行收益账本（单行 JSON）。失败返回 False，绝不抛给调用方。"""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return True
    except Exception:  # pragma: no cover - 账本是旁路，写不进去也不影响执行
        return False


async def capture_terminal_payoff(db, task, status: str) -> dict[str, Any] | None:
    """任务终态时采集一次收益并落账本。

    数据全部来自既有事实源：``subtasks`` 的状态分布、``llm_usage_records`` 的
    调用与金额、任务的创建/更新时间。任何一步失败都返回 None（旁路，不影响任务）。
    """
    path = ledger_path()
    if path is None:
        return None
    try:
        from sqlalchemy import func, select

        from app.models.billing import LLMUsageRecord
        from app.models.task import SubTask

        rows = await db.execute(select(SubTask.status, func.count()).where(SubTask.task_id == task.id).group_by(SubTask.status))
        by_status = {str(state): int(count) for state, count in rows.all()}
        usage = await db.execute(
            select(
                func.count(LLMUsageRecord.id),
                func.coalesce(func.sum(LLMUsageRecord.total_tokens), 0),
                func.coalesce(func.sum(LLMUsageRecord.amount), 0),
            ).where(LLMUsageRecord.task_id == task.id)
        )
        calls, tokens, amount = usage.one()
        total = sum(by_status.values())
        done = by_status.get("completed", 0)
        created = getattr(task, "created_at", None)
        updated = getattr(task, "updated_at", None)
        duration = 0.0
        if created is not None and updated is not None:
            duration = max(0.0, (updated - created).total_seconds())
        record = {
            "kind": "terminal_payoff",
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "task_id": str(task.id),
            "execution_id": str(getattr(task, "execution_id", "") or ""),
            "profile": str(getattr(task, "runtime_profile", "") or ""),
            "status": status,
            "quality": 1.0 if status == "completed" else 0.0,
            "quality_detail": round(done / total, 6) if total else 0.0,
            "cost": int(calls or 0),
            "tokens": int(tokens or 0),
            "amount": float(amount or 0.0),
            "latency": round(duration, 3),
            "recovery": 1.0 if (status == "completed" and (by_status.get("failed", 0) or getattr(task, "dispatch_attempts", 0))) else 0.0,
            "stability": 0.0,
            "stability_scope": "batch",
            "subtasks": by_status,
            "dispatch_attempts": int(getattr(task, "dispatch_attempts", 0) or 0),
        }
        append_ledger(path, record)
        return record
    except Exception:  # pragma: no cover - 见上：旁路失败不影响编排结果
        return None
