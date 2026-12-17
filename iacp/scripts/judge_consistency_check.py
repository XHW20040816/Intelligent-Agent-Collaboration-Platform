#!/usr/bin/env python
"""判定器一致性抽检：用新版判定器重判另一臂已落盘的方案文本。

用途：当两个臂用了不同判定器版本（如 v4-pro 与 v4-pro-0813）时，跨臂差值
只有在"同一判定器对同一批方案结论一致"的前提下才能解释为模型差异。本脚本
把旧臂的方案原文用新判定器重跑一遍，输出逐题 old/new 与一致率。

用法（在 iacp/backend 下执行，需要可用的模型凭据）：
    python ../scripts/judge_consistency_check.py \
        --old-arm planning-v7-v4pro-mix --new-arm planning-v9-crossvendor5 \
        --judge-model deepseek-v4-pro-0813 --clone-from qwen-flash-2025-07-28
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "iacp" / "backend"
SCRIPTS_DIR = REPO_ROOT / "iacp" / "scripts"
DEFAULT_RESULTS = REPO_ROOT / "iacp" / "experiments" / "results"
DEFAULT_ARM = "extension_mixed_skill"

JudgeFn = Callable[[dict[str, Any]], Awaitable[bool]]


def load(run_dir: Path, arm: str = DEFAULT_ARM) -> dict[str, dict[str, Any]]:
    """按 task_id 收记录；目录不存在返回空字典（由调用方判空）。"""
    out: dict[str, dict[str, Any]] = {}
    if not run_dir.is_dir():
        return out
    for path in run_dir.rglob(f"planning-*-{arm}.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out[rec["task_id"]] = rec
    return out


def accepted(rec: dict[str, Any]) -> bool:
    """落盘时的旧结论：判定器接受 且 结构门通过。"""
    return bool(rec.get("accepted")) and bool((rec.get("structure") or {}).get("passed"))


async def rescan(ids: list[str], records: dict[str, dict[str, Any]], judge: JudgeFn) -> list[dict[str, Any]]:
    """逐题重判，返回 [{"task","old","new"}]；judge 由调用方注入，便于离线测试。"""
    rows: list[dict[str, Any]] = []
    for task in ids:
        rec = records[task]
        rows.append({"task": task, "old": accepted(rec), "new": bool(await judge(rec))})
    return rows


def summarize(rows: list[dict[str, Any]], judge_new: str, judge_old: str, arm: str) -> dict[str, Any]:
    """一致率与两边通过数；空输入一致率记 0 而不是抛除零。"""
    n = len(rows)
    agree = sum(1 for r in rows if r["old"] == r["new"]) / n if n else 0.0
    return {
        "judge_new": judge_new,
        "judge_old": judge_old,
        "arm": arm,
        "rows": rows,
        "agreement": round(agree, 4),
        "old_pass": sum(1 for r in rows if r["old"]),
        "new_pass": sum(1 for r in rows if r["new"]),
    }


def _make_judge(judge_model: str, clone_from: str | None) -> JudgeFn:
    """把生产判定链路包成 `rec -> bool`；模型配置走 run_experiments 的解析逻辑。"""
    sys.path.insert(0, str(BACKEND_DIR))
    sys.path.insert(0, str(SCRIPTS_DIR))
    from run_experiments import _make_strict, _resolve_model_cfg  # noqa: PLC0415

    from harness.planning import judge_plan_acceptance, judge_plan_structure  # noqa: PLC0415

    async def judge(rec: dict[str, Any]) -> bool:
        cfg = await _resolve_model_cfg(judge_model, "db", clone_from)
        if cfg is None:
            raise RuntimeError(f"找不到判定器配置：{judge_model}（可用 --clone-from 借用同源凭据）")
        call = _make_strict(cfg)
        plan = rec.get("plan") or ""
        verdict = await judge_plan_acceptance(
            rec["topic"], plan, call, rec.get("required_dimensions") or None
        )
        return bool(verdict["accepted"]) and judge_plan_structure(plan)["passed"]

    # 每次调用都重新解析配置：shard 并发/凭据轮换时避免复用过期 token。
    return judge


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="判定器一致性抽检")
    parser.add_argument("--results-dir", default=str(DEFAULT_RESULTS))
    parser.add_argument("--old-arm", default="planning-v7-v4pro-mix", help="被重判的旧臂目录")
    parser.add_argument("--new-arm", default="planning-v9-crossvendor5", help="提供题号集合的臂目录")
    parser.add_argument("--arm", default=DEFAULT_ARM, help="臂名（文件后缀）")
    parser.add_argument("--judge-model", default="deepseek-v4-pro-0813")
    parser.add_argument("--clone-from", default=None, help="借用同源凭据的已注册模型名")
    parser.add_argument("--out", default=None, help="输出 JSON（默认写 results/_judge_consistency.json）")
    args = parser.parse_args(argv)

    root = Path(args.results_dir)
    old = load(root / args.old_arm, args.arm)
    new = load(root / args.new_arm, args.arm)
    if not old or not new:
        print(f"缺记录：old={len(old)} 条（{root / args.old_arm}），new={len(new)} 条（{root / args.new_arm}）")
        return 1
    ids = [t for t in sorted(new) if t in old]
    print(f"重叠题数 {len(ids)}")

    rows = await rescan(ids, old, _make_judge(args.judge_model, args.clone_from))
    for r in rows:
        print(f"{r['task']}: 旧判定={r['old']} 重判={r['new']}", flush=True)
    summary = summarize(rows, args.judge_model, "旧判定器（落盘时）", args.arm)
    print(f"\n一致率 {summary['agreement']:.3f}（{len(ids) - sum(1 for r in rows if r['old'] != r['new'])}/{len(ids)}）")
    print(f"旧判定通过 {summary['old_pass']}/{len(ids)}；重判通过 {summary['new_pass']}/{len(ids)}")

    out = Path(args.out) if args.out else root / "_judge_consistency.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"逐题明细已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
