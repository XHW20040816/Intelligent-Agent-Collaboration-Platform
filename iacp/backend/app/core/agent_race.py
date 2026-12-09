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

import asyncio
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


def _merge_outputs(best: RaceCandidate, winners: list[RaceCandidate]) -> tuple[dict, list[dict]]:
    """在择优基础上做结构化合并：保留胜出正文，合并互不冲突的附属产物。

    正文（code/content/tests）是同一份实现的不同版本，不能拼接；files 按
    路径合并——冲突路径保留胜出者内容，但记录一条冲突事件（谁与谁不一致），
    由上层持久化到 race_conflicts 表供人工裁决。warnings / notes 去重合并。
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
                if existing is not None and existing != content:
                    conflicts.append({
                        "path": path,
                        "winner_agent_id": best.agent_id,
                        "other_agent_id": candidate.agent_id,
                        "resolution": "winner",
                    })
                else:
                    merged_files.setdefault(path, content)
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
