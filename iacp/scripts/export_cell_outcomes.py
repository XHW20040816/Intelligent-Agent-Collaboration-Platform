"""把逐次实验记录导出成"可入库的逐格结果表"（不含模型原文）。

背景：`experiments/results/` 被 .gitignore 整体忽略（逐次记录里有模型全文与任务原文），
于是"87/90 vs 87/90 vs 37/90"这类头条数字在 clone 下来的仓库里只剩一张聚合表，
答辩时被问"原始数据呢"很难自证。本脚本只保留**复算需要的字段**——
臂 / 题 / 重复轮次 / 是否接受 / 结构是否达标 / 缺陷条数 / 调用数 / 字符数 / 耗时——
把模型原文（plan、review 正文）丢掉，产出几百行、几十 KB 的 JSON+CSV，
可以放心入库。

用法：
    python export_cell_outcomes.py --root results/planning-v4/planning
    python export_cell_outcomes.py --root results/planning-v7-v4pro-mix
    python export_cell_outcomes.py --root results/planning-v4/planning --out results/planning-v4/per-cell-outcomes.json

产出（默认写在 --root 的上两级或 --root 自身，见 --out）：
    per-cell-outcomes.json / per-cell-outcomes.csv
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

KEEP_NUMERIC = ("duration_seconds",)


def blockers_count(review) -> int:
    """缺陷条数：review 可能是 dict（含 blockers 列表）或纯文本结论。"""
    if isinstance(review, dict):
        bl = review.get("blockers")
        if isinstance(bl, list):
            return len(bl)
        return 1 if review.get("verdict") in ("reject", "fail") else 0
    if isinstance(review, str):
        return review.count("\n- ") if "- " in review else 0
    return 0


def row_of(rec: dict, path: Path, root: Path) -> dict | None:
    if not isinstance(rec, dict) or not rec.get("arm"):
        return None
    usage = rec.get("usage") or {}
    judge = rec.get("judge_usage") or {}
    structure = rec.get("structure") or {}
    row = {
        "arm": rec.get("arm"),
        "task_id": rec.get("task_id"),
        "run_id": rec.get("run_id"),
        "repeat": str(path.relative_to(root)).split("\\")[0].split("/")[0],
        "accepted": bool(rec.get("accepted")),
        "structure_passed": bool(structure.get("passed")),
        "stage_markers": structure.get("stage_markers"),
        "blockers": blockers_count(rec.get("review")),
        "model_calls": usage.get("model_calls"),
        "prompt_chars": usage.get("prompt_chars"),
        "completion_chars": usage.get("completion_chars"),
        "judge_model": rec.get("judge_model") or "",
        "judge_calls": judge.get("model_calls"),
        "error": (rec.get("error") or "")[:120],
        "retried": bool(rec.get("retried")),
        "backend": rec.get("backend") or "",
    }
    for k in KEEP_NUMERIC:
        row[k] = rec.get(k)
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="含 planning-*.json 的结果目录")
    ap.add_argument("--out", default="", help="输出前缀（不带扩展名）")
    args = ap.parse_args()
    root = Path(args.root)
    rows = []
    for p in sorted(root.rglob("planning-*.json")):
        if p.name.endswith("-summary.json"):
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 坏文件跳过并计数
            continue
        row = row_of(rec, p, root)
        if row:
            rows.append(row)

    if not rows:
        print(f"没有可导出的记录: {root}")
        return 1

    out_prefix = Path(args.out) if args.out else root.parent / "per-cell-outcomes"
    out_json = out_prefix.with_suffix(".json")
    out_csv = out_prefix.with_suffix(".csv")
    arms: dict[str, dict] = {}
    for r in rows:
        a = arms.setdefault(r["arm"], {"cells": 0, "accepted": 0, "errors": 0})
        a["cells"] += 1
        a["accepted"] += int(r["accepted"])
        a["errors"] += int(bool(r["error"]))
    payload = {
        "source_root": str(root),
        "note": "逐格结果表：只含复算所需字段，模型原文（plan/review）已剔除，可入库。",
        "cells_total": len(rows),
        "by_arm": {
            k: {**v, "accept_rate": round(v["accepted"] / max(v["cells"], 1), 4)}
            for k, v in sorted(arms.items())
        },
        "cells": rows,
    }
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with out_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f"cells={len(rows)} -> {out_json.name}")
    for k, v in sorted(arms.items()):
        print(f"  {k}: {v['accepted']}/{v['cells']} = {v['accepted'] / max(v['cells'], 1):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
