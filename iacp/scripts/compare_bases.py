"""跨基座复现对照：同一六臂阶梯在 v4-pro 与 flash 两个基座上的逐题一致性。

用法：
    python compare_bases.py --a results/planning-v7-v4pro-mix --b results/planning-v8-flash

产出：
    <b>/cross-base-compare.json 与终端表格。
判定器相同（均 deepseek-v4-pro），因此两轮的差别只来自“生成基座”。
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

ARMS = [
    "baseline",
    "baseline_rubric",
    "baseline_rubric_skill",
    "extension",
    "extension_skill",
    "extension_mixed_skill",
]

SHORT = {
    "baseline": "baseline",
    "baseline_rubric": "rubric",
    "baseline_rubric_skill": "rubric+skill",
    "extension": "extension",
    "extension_skill": "ext+skill",
    "extension_mixed_skill": "ext+skill+mix",
}


def load(root: Path) -> dict[tuple[str, str], dict]:
    cells: dict[tuple[str, str], dict] = {}
    for p in root.rglob("planning-*.json"):
        if p.name.endswith("-summary.json") or "_retry" in str(p):
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 坏文件跳过，统计里不计
            continue
        if not isinstance(rec, dict) or not rec.get("arm"):
            continue
        if rec.get("error"):
            continue
        key = (rec["arm"], rec.get("task_id", ""))
        cells[key] = rec
    return cells


def rate(cells: dict, arm: str) -> tuple[int, int]:
    hits = [k for k in cells if k[0] == arm]
    ok = sum(1 for k in hits if cells[k].get("accepted"))
    return ok, len(hits)


def boot_agree(pairs: list[bool], n: int = 2000, seed: int = 20261214) -> list[float]:
    if not pairs:
        return [0.0, 0.0]
    rng = random.Random(seed)
    means = []
    for _ in range(n):
        sample = [pairs[rng.randrange(len(pairs))] for _ in range(len(pairs))]
        means.append(sum(sample) / len(sample))
    means.sort()
    return [round(means[int(0.025 * n)], 4), round(means[int(0.975 * n) - 1], 4)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True, help="v4-pro 基座结果目录")
    ap.add_argument("--b", required=True, help="flash 基座结果目录")
    args = ap.parse_args()
    ra, rb = Path(args.a), Path(args.b)
    A, B = load(ra), load(rb)

    rows = []
    for arm in ARMS:
        aok, an = rate(A, arm)
        bok, bn = rate(B, arm)
        rows.append(
            {
                "arm": arm,
                "v4pro": {"pass": aok, "n": an, "rate": round(aok / an, 4) if an else 0.0},
                "flash": {"pass": bok, "n": bn, "rate": round(bok / bn, 4) if bn else 0.0},
                "delta_flash_minus_pro": round((bok / bn if bn else 0) - (aok / an if an else 0), 4),
            }
        )

    # 逐题一致性：同一题、同一臂，两个基座判定是否相同
    per_arm_agree = {}
    all_pairs: list[bool] = []
    for arm in ARMS:
        pairs = []
        for (a_arm, task), rec_a in A.items():
            if a_arm != arm:
                continue
            rec_b = B.get((arm, task))
            if rec_b is None:
                continue
            pairs.append(bool(rec_a.get("accepted")) == bool(rec_b.get("accepted")))
        per_arm_agree[arm] = {
            "n": len(pairs),
            "agree": round(sum(pairs) / len(pairs), 4) if pairs else 0.0,
        }
        all_pairs.extend(pairs)

    out = {
        "a": str(ra),
        "b": str(rb),
        "judge": "deepseek-v4-pro (两轮相同)",
        "arms": rows,
        "per_arm_agreement": per_arm_agree,
        "overall_agreement": {
            "n": len(all_pairs),
            "agree": round(sum(all_pairs) / len(all_pairs), 4) if all_pairs else 0.0,
            "ci": boot_agree(all_pairs),
        },
    }
    (rb / "cross-base-compare.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("| 臂 | v4-pro 基座 | flash 基座 | Δ(flash−pro) | 逐题判定一致率 |")
    print("|---|---:|---:|---:|---:|")
    for r in rows:
        ag = per_arm_agree[r["arm"]]
        print(
            f"| {SHORT[r['arm']]} | {r['v4pro']['pass']}/{r['v4pro']['n']}"
            f" ({r['v4pro']['rate']:.3f}) | {r['flash']['pass']}/{r['flash']['n']}"
            f" ({r['flash']['rate']:.3f}) | {r['delta_flash_minus_pro']:+.3f}"
            f" | {ag['n']} 题 / {ag['agree']:.3f} |"
        )
    o = out["overall_agreement"]
    print(f"\n总体逐题一致率 {o['agree']:.3f}（n={o['n']}，CI {o['ci']}）")
    print(f"saved: {rb / 'cross-base-compare.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
