"""编排准入策略的运行期影子记录：先把"该不该编排"的判断落到日志里，再谈拦截。

为什么只做影子：``orchestration_policy.decide()`` 是纯函数，输入是"任务有没有可
验证信号"和"首轮通过率预估"。后者目前只有批次级实测（0.9667），没有单任务级
的可靠预估；拿批次均值去拦单个任务，等于用一个统计量决定具体请求的命运。所以
本模块只做三件事：读任务事实、算出决策、把决策与理由写进收益账本和日志，**不改
变任何执行路径**。等影子样本攒够、能对上"决策=单次但实际失败"这类反例，再打开
拦截。

模式由 ``ORCH_GATE_MODE`` 控制：

- ``off``（默认）：完全不记录，行为与接入前一致；
- ``shadow``：记录决策，不干预执行。这是上线前的唯一推荐模式。

本模块刻意不提供 ``enforce``：没有样本支撑的强制拦截比不拦更危险，需要单独评审。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from loguru import logger

from app.pro.orchestration_policy import Decision, PolicyParams, decide
from app.pro.payoff import append_ledger, ledger_path

MODES: tuple[str, ...] = ("off", "shadow")

# 首轮通过率的单任务预估来源。批次实测 87/90 = 0.9667（30 题 × 3 次，2026-12），
# 单任务没有独立预估，所以直接引用批次值，并在记录里标明来源，避免被当成实测。
BATCH_FIRST_PASS = 0.9667
FIRST_PASS_SOURCE = "batch:planning-v4 87/90"

# 被视为"产出可被机器验证"的智能体：代码与测试产物能过编译/入口/依赖图检查，
# 文档与审查产物只能由评审者打分，属于不可验证一侧。
VERIFIABLE_AGENT_TYPES: frozenset[str] = frozenset({"code_agent", "test_agent"})


def gate_mode() -> str:
    """当前模式；非法值按 off 处理（宁可少记，也不要按错模式跑）。"""
    raw = str(os.getenv("ORCH_GATE_MODE", "") or "").strip().lower()
    return raw if raw in MODES else "off"


def task_is_verifiable(task: Any) -> bool:
    """任务是否落在"可验证"一侧：DAG 里至少有一个代码/测试节点。

    只看节点类型，不看文件后缀——产物是否真能编译，要到执行后才知道；这里要
    回答的是"这个任务有没有可能被机器判对错"，属于执行前的先验判断。
    """
    dag = getattr(task, "dag_definition", None) or {}
    nodes = dag.get("nodes") if isinstance(dag, dict) else None
    if not isinstance(nodes, list):
        return False
    for node in nodes:
        if isinstance(node, dict) and str(node.get("agent_type") or "") in VERIFIABLE_AGENT_TYPES:
            return True
    return False


def shadow_decision(
    task: Any,
    predicted_first_pass: float = BATCH_FIRST_PASS,
    cost_weight: float = 0.10,
    params: PolicyParams | None = None,
) -> dict[str, Any]:
    """算一次准入决策并整理成可落盘的记录（纯计算，不写盘、不碰数据库）。"""
    verifiable = task_is_verifiable(task)
    decision: Decision = decide(
        verifiable=verifiable,
        predicted_first_pass=predicted_first_pass,
        cost_weight=cost_weight,
        params=params,
    )
    return {
        "kind": "orchestration_gate",
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "task_id": str(getattr(task, "id", "") or ""),
        "verifiable": verifiable,
        "predicted_first_pass": round(float(predicted_first_pass), 4),
        "first_pass_source": FIRST_PASS_SOURCE,
        "cost_weight": float(cost_weight),
        "action": decision.action,
        "expected_gain": decision.score,
        # 影子模式下的核心观测字段：若为 True，说明这条任务在"该不该编排"上
        # 与现行行为（一律编排）相反，属于需要人工复核的样本。
        "would_skip_orchestration": decision.action != "orchestrate",
        "reasons": list(decision.reasons),
    }


def record_gate_decision(task: Any, payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """按当前模式记录一次决策：off 直接返回 None，shadow 落账本 + 日志。

    任何异常都吞掉：影子记录是旁路，不能因为写日志失败影响任务执行。
    """
    if gate_mode() != "shadow":
        return None
    try:
        record = payload if payload is not None else shadow_decision(task)
        record = dict(record)
        record["mode"] = "shadow"
        path = ledger_path()
        if path is None or not append_ledger(path, record):
            # 没有配账本也不丢观测：退化为单行日志，仍可事后统计。
            logger.info("编排准入影子记录 " + json.dumps(record, ensure_ascii=False, sort_keys=True))
        return record
    except Exception:  # pragma: no cover - 旁路，失败不影响执行
        logger.warning("编排准入影子记录失败", exc_info=True)
        return None
