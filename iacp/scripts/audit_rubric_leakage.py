"""统计方案正文里的“自评结论”与“四维清单”占比，按实验臂与判定结果交叉。

为什么需要它：判定器读的输入就是这段正文。如果正文里本来就写着
`accepted=true`、"四个质量维度均具备…满足判定规则"，判定器看到的是一个
已经替它下过结论的文档，通过率就不能只归因于方案质量。这个脚本把该现象
量化成可复算的比率，不做任何因果推断。

用法（在 iacp/backend 下）：
    python ../scripts/audit_rubric_leakage.py --root ../experiments/results --out ../experiments/blind-audit/leakage-audit
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

PATTERNS = {
    "self_verdict": r"accepted\s*=\s*(true|false)",
    "dim_checklist": r"四个(质量)?维度|###?\s*[1-4]\)\s*(数据一致性|幂等性|失败处理|可观测性)",
    "judge_rule": r"满足判定规则|判定规则|阻断项",
    "tick_marks": r"✅",
}


def scan(root: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or "arm" not in rec or "task_id" not in rec:
            continue
        plan = str(rec.get("plan") or "")
        row = {
            "arm": str(rec["arm"]),
            "task_id": str(rec["task_id"]),
            "run_id": str(rec.get("run_id") or ""),
            "accepted": bool(rec.get("accepted")),
            "empty": not plan.strip(),
            "chars": len(plan),
        }
        for name, pattern in PATTERNS.items():
            row[name] = bool(re.search(pattern, plan, flags=re.IGNORECASE))
        rows.append(row)
    return rows


def _rate(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


def summarize(rows: list[dict]) -> dict:
    scored = [r for r in rows if not r["empty"]]
    per_arm: dict[str, dict] = {}
    for arm in sorted({r["arm"] for r in scored}):
        subset = [r for r in scored if r["arm"] == arm]
        accepted = [r for r in subset if r["accepted"]]
        per_arm[arm] = {
            "n": len(subset),
            "accepted": len(accepted),
            "accept_rate": _rate(len(accepted), len(subset)),
            "self_verdict_rate": _rate(sum(1 for r in subset if r["self_verdict"]), len(subset)),
            "dim_checklist_rate": _rate(sum(1 for r in subset if r["dim_checklist"]), len(subset)),
            "self_verdict_rate_when_accepted": _rate(sum(1 for r in accepted if r["self_verdict"]), len(accepted)),
            "self_verdict_rate_when_rejected": _rate(
                sum(1 for r in subset if not r["accepted"] and r["self_verdict"]),
                len([r for r in subset if not r["accepted"]]),
            ),
        }
    with_verdict = [r for r in scored if r["self_verdict"]]
    without = [r for r in scored if not r["self_verdict"]]
    return {
        "n": len(scored),
        "empty": len(rows) - len(scored),
        "overall": {
            "accept_rate": _rate(sum(1 for r in scored if r["accepted"]), len(scored)),
            "self_verdict_rate": _rate(len(with_verdict), len(scored)),
            "accept_rate_with_self_verdict": _rate(sum(1 for r in with_verdict if r["accepted"]), len(with_verdict)),
            "accept_rate_without_self_verdict": _rate(sum(1 for r in without if r["accepted"]), len(without)),
        },
        "by_arm": per_arm,
    }


def render(summary: dict) -> str:
    lines = [
        f"- 非空方案：{summary['n']} 份（空方案 {summary['empty']} 份单列，不参与比率）",
        f"- 整体通过率 {summary['overall']['accept_rate']:.1%}；正文含自评结论的比例 "
        f"{summary['overall']['self_verdict_rate']:.1%}",
        f"- 含自评结论时的通过率 {summary['overall']['accept_rate_with_self_verdict']:.1%}"
        f"（{summary['overall']['accept_rate_with_self_verdict'] - summary['overall']['accept_rate_without_self_verdict']:+.1%} "
        "相对不含自评结论）",
        "",
        "| 臂 | 方案数 | 通过率 | 自评结论占比 | 四维清单占比 | 通过样本中带自评 | 未通过样本中带自评 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, row in summary["by_arm"].items():
        lines.append(
            f"| {arm} | {row['n']} | {row['accept_rate']:.1%} | {row['self_verdict_rate']:.1%} | "
            f"{row['dim_checklist_rate']:.1%} | {row['self_verdict_rate_when_accepted']:.1%} | "
            f"{row['self_verdict_rate_when_rejected']:.1%} |"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="方案正文自评结论泄漏审计（确定性、可复算）")
    parser.add_argument("--root", required=True, help="实验结果根目录（递归找 planning-*.json）")
    parser.add_argument("--out", required=True, help="输出目录")
    args = parser.parse_args()

    rows = scan(Path(args.root))
    if not rows:
        print(f"未找到记录: {args.root}")
        return 2
    summary = summarize(rows)
    text = render(summary)
    print(text)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "leakage.json").write_text(
        json.dumps({"root": str(args.root), "summary": summary, "records": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out / "leakage.md").write_text(text + "\n", encoding="utf-8")
    print(f"\nsaved: {out / 'leakage.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
