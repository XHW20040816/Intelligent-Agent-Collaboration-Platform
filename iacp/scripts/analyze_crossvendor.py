#!/usr/bin/env python
"""跨厂商臂与同厂跨档混合臂的配对比较（离线，只读已落盘的实验记录）。

输出：各臂在相同题号上的通过率、Wilson 95% 区间、McNemar 精确 p、
逐题一致率与用量汇总。默认读 `iacp/experiments/results`：
跨厂商臂 `planning-v9-crossvendor5`、同厂 v4-pro 基座 `planning-v7-v4pro-mix`、
同厂 flash 基座 `planning-v8-flash`。

用法（在 iacp/backend 下，或任意目录只要给对 --results-dir）：
    python ../scripts/analyze_crossvendor.py
    python ../scripts/analyze_crossvendor.py --out ../experiments/results/_crossvendor_summary.json
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = REPO_ROOT / "iacp" / "experiments" / "results"
DEFAULT_ARM = "extension_mixed_skill"


def load(run_dir: Path, arm: str = DEFAULT_ARM) -> dict[str, dict[str, Any]]:
    """按 task_id 收记录；同一题多次重复时后者覆盖前者（本实验每题只跑一次）。"""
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


def passed(rec: dict[str, Any]) -> bool:
    """通过 = 判定器接受 且 结构门通过；有 error 一律不算通过。"""
    if rec.get("error"):
        return False
    return bool(rec.get("accepted")) and bool((rec.get("structure") or {}).get("passed"))


def wilson(k: int, n: int) -> tuple[float, float]:
    """Wilson 得分区间；n=0 返回 (0,0)，不抛异常。"""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    z = 1.96
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def mcnemar_exact(b: int, c: int) -> float:
    """只有不一致对的精确 McNemar；双尾且截到 1.0。"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2**n)
    return min(1.0, 2 * tail)


def usage_of(recs: list[dict[str, Any]]) -> dict[str, Any]:
    usage = [r.get("usage") or {} for r in recs]
    return {
        "cells": len(recs),
        "calls": sum(int(u.get("model_calls") or 0) for u in usage),
        "prompt_chars": sum(int(u.get("prompt_chars") or 0) for u in usage),
        "completion_chars": sum(int(u.get("completion_chars") or 0) for u in usage),
        "duration_sum": round(sum(float(r.get("duration_seconds") or 0) for r in recs), 1),
    }


def compare(arm: dict[str, dict[str, Any]], base: dict[str, dict[str, Any]], ids: list[str]) -> dict | None:
    """同一批题号上的配对统计；无重叠题返回 None。"""
    common = [t for t in ids if t in arm and t in base]
    if not common:
        return None
    k_a = sum(passed(arm[t]) for t in common)
    k_b = sum(passed(base[t]) for t in common)
    only_arm = sum(1 for t in common if passed(arm[t]) and not passed(base[t]))
    only_base = sum(1 for t in common if passed(base[t]) and not passed(arm[t]))
    lo_b, hi_b = wilson(k_b, len(common))
    return {
        "overlap": len(common),
        "arm_pass": k_a,
        "base_pass": k_b,
        "arm_ci": wilson(k_a, len(common)),
        "base_ci": (lo_b, hi_b),
        "delta": (k_a - k_b) / len(common),
        "agreement": sum(1 for t in common if passed(arm[t]) == passed(base[t])) / len(common),
        "only_arm": only_arm,
        "only_base": only_base,
        "mcnemar_p": mcnemar_exact(only_arm, only_base),
        "base_usage": usage_of([base[t] for t in common]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跨厂商臂配对分析")
    parser.add_argument("--results-dir", default=str(DEFAULT_RESULTS), help="实验结果根目录")
    parser.add_argument("--arm", default=DEFAULT_ARM, help="臂名（文件后缀）")
    parser.add_argument("--cross", default="planning-v9-crossvendor5", help="跨厂商臂目录名")
    parser.add_argument("--same", default="planning-v7-v4pro-mix", help="同厂 v4-pro 基座目录名")
    parser.add_argument("--flash", default="planning-v8-flash", help="同厂 flash 基座目录名")
    parser.add_argument("--out", help="可选：把汇总写成 JSON")
    args = parser.parse_args(argv)

    root = Path(args.results_dir)
    cross = load(root / args.cross, args.arm)
    if not cross:
        print(f"找不到跨厂商臂记录：{root / args.cross}（先跑该臂）")
        return 1
    ids = sorted(cross)
    k_cross = sum(passed(cross[t]) for t in ids)
    lo, hi = wilson(k_cross, len(ids))
    summary: dict[str, Any] = {
        "arm": args.arm,
        "cross": {"cells": len(ids), "pass": k_cross, "ci": (lo, hi), "usage": usage_of(list(cross.values()))},
        "baselines": {},
    }
    print(f"跨厂商臂通过 {k_cross}/{len(ids)} = {k_cross / len(ids):.3f} 95%CI [{lo:.3f}, {hi:.3f}]")
    print("  用量:", summary["cross"]["usage"])

    for label, name in (("同厂跨档(v4-pro 基座)", args.same), ("同厂跨档(flash 基座)", args.flash)):
        base = load(root / name, args.arm)
        stats = compare(cross, base, ids)
        if stats is None:
            print(f"\n{label}: 无同题记录（{root / name}）")
            continue
        summary["baselines"][name] = stats
        print(f"\n{label}：重叠题 {stats['overlap']}")
        print(
            f"  跨厂商 {stats['arm_pass']}/{stats['overlap']} 95%CI "
            f"[{stats['arm_ci'][0]:.3f}, {stats['arm_ci'][1]:.3f}]"
        )
        print(
            f"  同厂   {stats['base_pass']}/{stats['overlap']} 95%CI "
            f"[{stats['base_ci'][0]:.3f}, {stats['base_ci'][1]:.3f}]"
        )
        print(
            f"  差值 {stats['delta']:+.3f} | 逐题一致 {stats['agreement']:.3f} | "
            f"仅跨厂商过 {stats['only_arm']} / 仅同厂过 {stats['only_base']} | "
            f"McNemar p={stats['mcnemar_p']:.4f}"
        )
        print("  同厂用量:", stats["base_usage"])

    models: Counter[str] = Counter()
    judges: Counter[str] = Counter()
    for rec in cross.values():
        for value in (rec.get("role_models") or {}).values():
            models[str(value)] += 1
        judges[str(rec.get("judge_model"))] += 1
    summary["cross"]["role_models"] = dict(models)
    summary["cross"]["judges"] = dict(judges)
    print("\n跨厂商臂 role_models 计数:", dict(models))
    print("跨厂商臂 judge:", dict(judges))

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n汇总已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
