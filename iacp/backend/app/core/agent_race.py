"""同类型多 Agent 并行竞速与结果归并。

场景：同一子任务有多个同类型 Agent 在线。串行重试只能“失败后再换一个”，
竞速则是同时分发、各自校验，再按通过票数择优——单点模型抖动不会拖垮节点。

策略：
- 每个候选输出先过 ``validate``（与正式链路同一个校验器）；
- 通过数达到 ``min_agree`` 才认为有共识，否则抛 ``RaceNoConsensus``；
- 在通过的候选里优先选“警告更少、内容更长”的一份；
- 同时返回 conflict=True 表示候选内容互不相同，便于上层记录“发生过分歧”。
"""
from __future__ import annotations

import ast as _ast
import asyncio
import difflib as _difflib
from dataclasses import dataclass, field


class RaceNoConsensus(RuntimeError):
    """多 Agent 竞速未能形成多数共识。"""
    pass


@dataclass
class RaceCandidate:
    """竞速中单个 Agent 的候选结果。"""
    agent_id: str
    output: dict | None = None
    passed: bool = False
    warnings: int = 0
    error: str = ""


@dataclass
class RaceResult:
    """竞速的最终结果：胜出者、合并后的产物与全部候选。"""
    output: dict
    winner_id: str
    candidates: list[RaceCandidate] = field(default_factory=list)
    passed_count: int = 0
    conflict: bool = False
    # 同一路径在不同候选中内容不同：不再静默用胜出者覆盖，逐条记录供人工裁决
    file_conflicts: list[dict] = field(default_factory=list)


def _signature(output: dict | None) -> str:
    if not output:
        return ""
    text = str(output.get("code") or output.get("content") or output)
    return text.strip()


# ── 语义级冲突判定 ────────────────────────────────────────────────
# 只按路径判"有冲突/没冲突"信息量太低：两个 Agent 各自补了一个不同的函数，
# 与两个 Agent 把同一个函数改成两种写法，处置方式完全不同。这里在路径冲突
# 之上再做一层符号粒度分析（Python 用 ast，其它语言退化为行级 diff），把冲突
# 分成"可合并/真冲突"两类，供上层按策略决定保留胜出者还是回滚串行。
# （ast / difflib 的导入统一放在文件头，避免 E402）


def _py_symbols(source: str) -> dict[str, str] | None:
    """按顶层符号切分 Python 源码；非 Python 或语法错误返回 None。"""
    try:
        tree = _ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    symbols: dict[str, str] = {}
    for node in tree.body:
        seg = _ast.get_source_segment(source, node)
        if not seg:
            continue
        if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
            symbols[f"def:{node.name}"] = seg
        elif isinstance(node, (_ast.Import, _ast.ImportFrom)):
            names = ",".join(
                sorted(
                    (a.asname or a.name)
                    for a in (node.names or [])
                )
            )
            symbols[f"import:{names}"] = seg
        elif isinstance(node, _ast.Assign):
            for target in node.targets:
                if isinstance(target, _ast.Name):
                    symbols[f"assign:{target.id}"] = seg
        elif isinstance(node, _ast.AnnAssign) and isinstance(node.target, _ast.Name):
            symbols[f"assign:{node.target.id}"] = seg
    return symbols or None


def _line_ranges(base: str, other: str) -> list[list[int]]:
    """other 相对 base 的变更行区间（1-based，闭区间）。"""
    sm = _difflib.SequenceMatcher(a=base.splitlines(), b=other.splitlines(), autojunk=False)
    ranges: list[list[int]] = []
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        start = j1 + 1
        end = max(j2, j1 + 1)
        ranges.append([start, end])
    return ranges


def classify_file_conflict(winner_text: str, other_text: str, path: str = "") -> dict:
    """比较两份同一路径产物，返回冲突类型与可合并信息。

    kind 取值：
    - ``identical``：内容一致（不算冲突）；
    - ``symbol_disjoint``：双方改的是不同符号（函数/类/导入），可结构性合并；
    - ``symbol_overlap``：双方改了同名符号且内容不同，属于真冲突；
    - ``text_divergent``：无法做符号级分析（非 Python / 语法错误），按行区间
      只给出"改动位置"，由策略决定是否回滚。
    """
    if winner_text == other_text:
        return {"path": path, "kind": "identical", "ranges": [], "mergeable": True}

    w_syms = _py_symbols(winner_text)
    o_syms = _py_symbols(other_text)
    if w_syms and o_syms:
        overlap = sorted(
            name
            for name in set(w_syms) & set(o_syms)
            if w_syms[name] != o_syms[name]
        )
        winner_only = sorted(set(w_syms) - set(o_syms))
        other_only = sorted(set(o_syms) - set(w_syms))
        if overlap:
            return {
                "path": path,
                "kind": "symbol_overlap",
                "symbols": overlap[:20],
                "mergeable": False,
                "ranges": [],
            }
        return {
            "path": path,
            "kind": "symbol_disjoint",
            "winner_only": winner_only[:20],
            "other_only": other_only[:20],
            "mergeable": True,
            "ranges": [],
        }

    ranges = _line_ranges(winner_text, other_text)
    changed_lines = sum(max(0, end - start + 1) for start, end in ranges)
    total_lines = max(1, len(winner_text.splitlines()))
    # 少量局部改动可视为"补丁"；大段重写则更像两套互斥实现
    kind = "text_divergent" if changed_lines > max(20, total_lines * 0.3) else "text_patchable"
    return {
        "path": path,
        "kind": kind,
        "ranges": ranges[:50],
        "changed_lines": changed_lines,
        "mergeable": kind == "text_patchable",
    }


def _merge_outputs(best: RaceCandidate, winners: list[RaceCandidate]) -> tuple[dict, list[dict]]:
    """在择优基础上做结构化合并：保留胜出正文，合并互不冲突的附属产物。

    正文（code/content/tests）是同一份实现的不同版本，不能拼接；files 按
    路径合并——冲突路径保留胜出者内容，但记录一条冲突事件（谁与谁不一致、
    冲突粒度与可合并性），由上层持久化到 race_conflicts 表供人工裁决。
    warnings / notes 去重合并。
    """
    merged = dict(best.output or {})
    merged_files = dict(merged.get("files") or {}) if isinstance(merged.get("files"), dict) else {}
    merged_notes: list[str] = list(merged.get("warnings") or []) if isinstance(merged.get("warnings"), list) else []
    conflicts: list[dict] = []
    for candidate in winners:
        if candidate is best or not candidate.output:
            continue
        output = candidate.output
        files = output.get("files")
        if isinstance(files, dict):
            for path, content in files.items():
                existing = merged_files.get(path)
                if existing is None:
                    merged_files[path] = content
                    continue
                if existing == content:
                    continue
                # 路径级冲突：再做符号/行级判定，把"能合并"与"真冲突"分开
                analysis = classify_file_conflict(
                    str(existing), str(content), path=str(path)
                )
                conflicts.append({
                    "path": path,
                    "winner_agent_id": best.agent_id,
                    "other_agent_id": candidate.agent_id,
                    "resolution": "winner" if analysis["kind"] != "symbol_disjoint" else "merged",
                    "kind": analysis["kind"],
                    "mergeable": analysis.get("mergeable", False),
                    "ranges": analysis.get("ranges", []),
                    "symbols": analysis.get("symbols", []),
                    "other_line_count": len(str(content).splitlines()),
                })
        warnings = output.get("warnings")
        if isinstance(warnings, list):
            for item in warnings:
                if item not in merged_notes:
                    merged_notes.append(item)
    if merged_files:
        merged["files"] = merged_files
    if merged_notes:
        merged["warnings"] = merged_notes
    return merged, conflicts


def rollback_recommended(result: "RaceResult", policy: str = "accept_winner") -> bool:
    """按策略判断是否应放弃竞速结果、回滚到串行执行。

    ``rollback`` 策略下，只要存在不可合并的真冲突（同名符号改动 / 整段重写），
    合并结果就不再可信——两个 Agent 各自"通过校验"但互相矛盾，继续采用等于
    随机挑一个，不如回到单 Agent 串行链路（自愈重试有完整校验与回灌）。
    """
    if policy != "rollback":
        return False
    return any(
        c.get("kind") in ("symbol_overlap", "text_divergent") for c in result.file_conflicts
    )


async def budget_allows_race(
    db,
    owner_id: str | None,
    candidates: int,
    history_limit: int = 200,
) -> tuple[bool, str]:
    """竞速前的成本护栏：剩余额度不足以覆盖"多候选增量成本"就不竞速。

    竞速把同一子任务并行跑 N 次，成本按候选数线性上升。没有额度判断时，月初
    余额见底仍开竞速会把预算一次性打穿，故在此拦截。增量成本用该主体单次
    调用的平均金额估算（没有历史时按 0 处理，不阻塞）。预算读不到时**放行**
    ——护栏失败不应变成业务失败。
    """
    from decimal import Decimal

    from sqlalchemy import func, select

    from app.models.billing import LLMUsageRecord
    from app.services import usage_meter

    try:
        state = await usage_meter.budget_state(db, owner_id)
    except Exception as exc:  # pragma: no cover - 预算不可读时放行
        return True, f"budget unavailable: {exc}"
    if state.remaining is None:
        return True, "no budget limit"

    try:
        avg = (
            await db.execute(
                select(func.avg(LLMUsageRecord.amount)).where(
                    LLMUsageRecord.owner_id == owner_id
                )
            )
        ).scalar()
    except Exception:  # pragma: no cover - 聚合失败按无历史处理
        avg = None
    per_call = Decimal(str(avg or 0))
    extra = per_call * max(0, candidates - 1)
    if extra > 0 and state.remaining < extra:
        return False, (
            f"remaining={state.remaining} < estimated extra={extra} "
            f"({candidates} candidates × avg {per_call})"
        )
    return True, f"remaining={state.remaining} extra={extra}"


async def run_race(
    agent_ids: list[str],
    dispatch,
    validate,
    min_agree: int = 1,
    timeout: float | None = None,
) -> RaceResult:
    """并行分发并归并结果。

    dispatch(agent_id) -> dict；validate(agent_id, output) -> 带 passed/warnings 的对象。
    """
    if len(agent_ids) < 2:
        raise ValueError("race 至少需要两个候选 Agent")

    async def _one(agent_id: str) -> RaceCandidate:
        try:
            output = await dispatch(agent_id)
            result = await validate(agent_id, output)
            passed = bool(getattr(result, "passed", False))
            warnings = len(getattr(result, "warnings", []) or [])
            return RaceCandidate(agent_id, output, passed, warnings)
        except Exception as exc:
            return RaceCandidate(agent_id, None, False, 0, str(exc))

    tasks = [asyncio.create_task(_one(a)) for a in agent_ids]
    if timeout:
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            # cancel 只是发信号；必须 await 让底层 HTTP 连接/子协程在返回前收尾
            await asyncio.gather(*pending, return_exceptions=True)
        results = [t.result() for t in done if not t.cancelled() and t.exception() is None]
    else:
        results = await asyncio.gather(*tasks)

    winners = [r for r in results if r.passed and r.output is not None]
    if len(winners) < min_agree:
        errors = "; ".join(f"{r.agent_id[:8]}: {r.error}" for r in results if r.error)
        raise RaceNoConsensus(f"通过候选 {len(winners)} < {min_agree}; {errors}")

    best = sorted(
        winners,
        key=lambda r: (r.warnings, -len(_signature(r.output))),
    )[0]
    signatures = {_signature(r.output) for r in winners}
    merged, file_conflicts = _merge_outputs(best, winners)
    return RaceResult(
        output=merged,
        winner_id=best.agent_id,
        candidates=results,
        passed_count=len(winners),
        conflict=len(signatures) > 1,
        file_conflicts=file_conflicts,
    )
