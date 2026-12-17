"""读回盲评表，算“外部判据 vs 原判定”的一致率、κ、混淆矩阵与 Wilson 区间。

输入：build_blind_audit_pack.py 产出的包目录（含 form.csv 与 key/_key.json）。
输出：控制台 Markdown 表 + `<pack>/agreement.json` + `<pack>/agreement.md`。

口径：
- 外部判据通过 = C1/C2/C3 三项全为 1；任何空值视为未评完，直接报错，不猜。
- κ 用 Cohen's kappa（两评分者、二值）；小样本（<30）同时给原始计数，
  不把 κ 当唯一结论——κ 对边际分布极敏感，分层抽样会放大它。
- Wilson 区间只对两个通过率各自给，不做“差值显著性”的过度声明：
  配对比较在 n=15 上功效不足，写清 n 才算诚实。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

CRITERIA = ("C1", "C2", "C3")


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 得分区间，小样本比正态近似稳。"""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def cohen_kappa(a: list[bool], b: list[bool]) -> float:
    n = len(a)
    if n == 0:
        return 0.0
    po = sum(1 for x, y in zip(a, b, strict=False) if x == y) / n
    pa = sum(a) / n
    pb = sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if abs(1 - pe) < 1e-12:
        return 0.0
    return (po - pe) / (1 - pe)


def load(pack: Path) -> list[dict]:
    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    rows: list[dict] = []
    with (pack / "form.csv").open(encoding="utf-8-sig", newline="") as fh:
        for raw in csv.DictReader(fh):
            card_id = (raw.get("card_id") or "").strip()
            if not card_id:
                continue
            marks = []
            for c in CRITERIA:
                val = (raw.get(c) or "").strip()
                if val not in {"0", "1"}:
                    raise SystemExit(f"{card_id} 的 {c} 未填或非 0/1（当前={val!r}），先评完再算")
                marks.append(val == "1")
            meta = key.get(card_id)
            if meta is None:
                raise SystemExit(f"{card_id} 不在 key 里，包目录可能混了不同批次")
            rows.append(
                {
                    "card_id": card_id,
                    "C1": marks[0],
                    "C2": marks[1],
                    "C3": marks[2],
                    "external": all(marks),
                    "judge": bool(meta["judge_accepted"]),
                    "arm": meta["arm"],
                    "task_id": meta["task_id"],
                    "judge_review": meta.get("judge_review", ""),
                    "note": (raw.get("verdict_note") or "").strip(),
                }
            )
    return rows


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    ext = [r["external"] for r in rows]
    jud = [r["judge"] for r in rows]
    tp = sum(1 for e, j in zip(ext, jud, strict=False) if e and j)
    fn = sum(1 for e, j in zip(ext, jud, strict=False) if not e and j)
    fp = sum(1 for e, j in zip(ext, jud, strict=False) if e and not j)
    tn = sum(1 for e, j in zip(ext, jud, strict=False) if not e and not j)
    per_criterion = {
        c: {"pass": sum(1 for r in rows if r[c]), "rate": round(sum(1 for r in rows if r[c]) / n, 4)} for c in CRITERIA
    }
    by_arm: dict[str, dict] = {}
    for r in rows:
        slot = by_arm.setdefault(r["arm"], {"n": 0, "external": 0, "judge": 0})
        slot["n"] += 1
        slot["external"] += int(r["external"])
        slot["judge"] += int(r["judge"])
    return {
        "n": n,
        "external_pass": sum(ext),
        "external_rate": round(sum(ext) / n, 4),
        "external_ci95": [round(x, 4) for x in wilson(sum(ext), n)],
        "judge_pass": sum(jud),
        "judge_rate": round(sum(jud) / n, 4),
        "judge_ci95": [round(x, 4) for x in wilson(sum(jud), n)],
        "table": {"both_pass": tp, "judge_only": fn, "external_only": fp, "neither": tn},
        "agreement": round((tp + tn) / n, 4),
        "kappa": round(cohen_kappa(ext, jud), 4),
        "per_criterion": per_criterion,
        "by_arm": by_arm,
        "disagree_judge_passed": [r for r in rows if r["judge"] and not r["external"]],
        "disagree_judge_rejected": [r for r in rows if r["external"] and not r["judge"]],
    }


def render(summary: dict, rows: list[dict]) -> str:
    s = summary
    t = s["table"]
    lines = [
        f"- 样本：{s['n']} 张（分层抽样，同题不重复）",
        f"- 外部判据通过：{s['external_pass']}/{s['n']} = {s['external_rate']:.1%}（Wilson 95% CI "
        f"[{s['external_ci95'][0]:.1%}, {s['external_ci95'][1]:.1%}]）",
        f"- 原判定通过：{s['judge_pass']}/{s['n']} = {s['judge_rate']:.1%}（Wilson 95% CI "
        f"[{s['judge_ci95'][0]:.1%}, {s['judge_ci95'][1]:.1%}]）",
        f"- 一致率 {s['agreement']:.1%}，Cohen's κ = {s['kappa']:+.3f}",
        "",
        "|  | 原判定通过 | 原判定不通过 |",
        "|---|---:|---:|",
        f"| **外部判据通过** | {t['both_pass']} | {t['external_only']} |",
        f"| **外部判据不通过** | {t['judge_only']} | {t['neither']} |",
        "",
        "| 判据 | 通过数 | 通过率 |",
        "|---|---:|---:|",
    ]
    for c, row in s["per_criterion"].items():
        lines.append(f"| {c} | {row['pass']} | {row['rate']:.1%} |")

    lines += ["", "| 臂 | 卡数 | 外部通过 | 原判定通过 |", "|---|---:|---:|---:|"]
    for arm, row in sorted(s["by_arm"].items()):
        lines.append(f"| {arm} | {row['n']} | {row['external']} | {row['judge']} |")

    if s["disagree_judge_passed"]:
        lines += ["", "**原判定放行、外部判据不放行**：", ""]
        for r in s["disagree_judge_passed"]:
            why = [c for c in CRITERIA if not r[c]]
            lines.append(f"- `{r['card_id']}`（{r['arm']}，{r['task_id']}）：未过 {'/'.join(why)} — {r['note']}")
    if s["disagree_judge_rejected"]:
        lines += ["", "**原判定拦下、外部判据放行**：", ""]
        for r in s["disagree_judge_rejected"]:
            lines.append(f"- `{r['card_id']}`（{r['arm']}，{r['task_id']}）：{r['note']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="盲评表 vs 原判定：一致率 / κ / 混淆矩阵")
    parser.add_argument("--pack", required=True, help="盲评包目录（含 form.csv 与 key/_key.json）")
    args = parser.parse_args()

    pack = Path(args.pack)
    rows = load(pack)
    summary = summarize(rows)
    text = render(summary, rows)
    print(text)

    (pack / "agreement.json").write_text(
        json.dumps({"summary": {k: v for k, v in summary.items() if not k.startswith("disagree")},
                    "cards": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (pack / "agreement.md").write_text(text + "\n", encoding="utf-8")
    print(f"\nsaved: {pack / 'agreement.md'} / agreement.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
