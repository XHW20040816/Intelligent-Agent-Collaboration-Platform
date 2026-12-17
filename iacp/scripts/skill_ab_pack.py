"""技能层对照盲评包：同一题在"无技能 / 有技能"两个臂上各取一份，配对比较可落地性。

为回答一个问题：可落地口径下"加 plan-writing 后 +43~57pp"是判据的伪影，还是真的看得出来？
做法是配对盲评——同一 task_id 的两份方案，一份来自 baseline_rubric，一份来自
baseline_rubric_skill，打乱顺序、去掉臂名，由评分者独立按 C1/C2/C3 打，再与自动化判据对照。

两个子命令：
- build：从实验记录里抽 N 个任务 × 2 臂，脱敏成卡片 + 表单 + 隐藏答案；
- score：读回表单，报"人工 vs 机械"的逐判据一致率，以及技能组/无技能组的人工通过率
  （Wilson 区间）与配对结果。

盲的边界：答案在 `key/_key.json`，`index.csv` 只留卡号与清洗统计，评分者只看 `cards/`。
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import random
import re
from pathlib import Path

CLEAN_LINES = re.compile(
    r"accepted\s*=\s*true|四个质量维度|通过判定规则|自我评估|自评结论|本方案通过|判定结果[:：]"
)
ARM_STRIP = re.compile(r"baseline_rubric_skill|baseline_rubric|builtin-debate|extension", re.IGNORECASE)


def _module(name: str):
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_records(root: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or "arm" not in rec or "task_id" not in rec:
            continue
        if not str(rec.get("plan") or "").strip():
            continue
        out.append({**rec, "_file": str(path)})
    return out


def clean_plan(plan: str) -> tuple[str, int]:
    kept, removed = [], 0
    for line in str(plan).splitlines():
        if CLEAN_LINES.search(line):
            removed += 1
            continue
        kept.append(ARM_STRIP.sub("", line))
    return "\n".join(kept).strip(), removed


def build(root: Path, out: Path, pairs: int, arm_a: str, arm_b: str, seed: int) -> int:
    records = load_records(root)
    by_task: dict[str, dict[str, dict]] = {}
    for rec in records:
        if rec["arm"] in (arm_a, arm_b):
            by_task.setdefault(str(rec["task_id"]), {})[rec["arm"]] = rec
    both = {t: v for t, v in by_task.items() if arm_a in v and arm_b in v}
    if len(both) < pairs:
        print(f"可选配对任务只有 {len(both)} 个，少于要求的 {pairs}")
        return 2
    rng = random.Random(seed)
    tasks = sorted(both)
    picked = rng.sample(tasks, pairs)

    cards: list[dict] = []
    for task in picked:
        for arm in (arm_a, arm_b):
            rec = both[task][arm]
            text, removed = clean_plan(rec.get("plan") or "")
            cards.append(
                {
                    "task_id": task,
                    "arm": arm,
                    "topic": rec.get("topic") or task,
                    "plan": text,
                    "removed": removed,
                    "chars": len(text),
                    "judge_accepted": bool(rec.get("accepted")),
                    "source_file": rec["_file"],
                }
            )
    rng.shuffle(cards)

    (out / "cards").mkdir(parents=True, exist_ok=True)
    (out / "key").mkdir(parents=True, exist_ok=True)
    key: dict[str, dict] = {}
    index_rows = []
    for i, card in enumerate(cards, start=1):
        cid = f"card-{i:02d}"
        body = "\n".join(
            [
                f"# 卡片 {i:02d}",
                "",
                f"**任务**：{card['topic']}",
                "",
                "---",
                "",
                card["plan"],
                "",
            ]
        )
        (out / "cards" / f"{cid}.md").write_text(body, encoding="utf-8")
        key[cid] = {
            "task_id": card["task_id"],
            "arm": card["arm"],
            "judge_accepted": card["judge_accepted"],
            "source_file": card["source_file"],
        }
        index_rows.append(
            {
                "card_id": cid,
                "chars": card["chars"],
                "leak_lines_removed": card["removed"],
            }
        )

    (out / "key" / "_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out / "index.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["card_id", "chars", "leak_lines_removed"])
        writer.writeheader()
        writer.writerows(index_rows)
    with (out / "form.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["card_id", "C1", "C2", "C3", "verdict_note"])
        for row in index_rows:
            writer.writerow([row["card_id"], "", "", "", ""])
    with (out / "form-rater2.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["card_id", "C1", "C2", "C3", "verdict_note"])
        for row in index_rows:
            writer.writerow([row["card_id"], "", "", "", ""])

    (out / "README.md").write_text(
        "\n".join(
            [
                "# 技能层对照盲评包",
                "",
                f"- 来源：`{root}`；配对臂：`{arm_a}`（无技能） vs `{arm_b}`（+plan-writing）。",
                f"- 规模：{len(picked)} 个任务 × 2 臂 = {len(cards)} 张卡，随机顺序（seed {seed}）。",
                "- 卡片已去掉臂名与自评结论行；答案在 `key/_key.json`，评分只看 `cards/`。",
                "- 独立评分：只看 `cards/`，**不要打开 `key/`**；两名评分者各用一张表单，"
                "`form.csv` 与 `form-rater2.csv` 互不通气。",
                "",
                "## 判据（固定，不随结果调整）",
                "",
                "三判据全部通过才算这张卡通过；任一不过即不通过。",
                "",
                "| 判据 | 通过的样子 | 常见不过的样子 |",
                "|---|---|---|",
                "| C1 契约可执行 | 写出了**表或接口的具体字段/路径**，且带唯一键、状态码或约束 | 只说\"设计订单表\"，无字段、无约束；只有架构图式描述 |",
                "| C2 失败路径闭环且参数自洽 | 超时 / 重试 / 降级 / 补偿至少成链；**声明次数与列出的退避间隔个数一致**（\"最多重试 3 次，退避 1s/4s/16s\"） | 同段里\"最多 5 次\"却只列 4 个间隔；只有\"失败重试\"四个字 |",
                "| C3 有可判定验收条件 | 有可对照的数字或可判定的期望状态（P99、行数不变、重复 10 次只落 1 条、对账差异=0） | 只写\"输出报表\"\"模拟验证\"\"提升稳定性\"；只有告警阈值而无任何验收口径 |",
                "",
                "**边界约定（先定后打，避免中途改口径）**：",
                "",
                "1. 退避序列带省略号（`1s/2s/4s…上限 10min`）视为继续递增，**不按个数不符判矛盾**。",
                "2. 没有\"验收\"小标题，但通篇给足了可对照阈值（如 P99<14min、对账差异=0）→ C3 记通过。",
                "3. 只有告警阈值、没有\"做到什么算完成\"的 → C3 不通过（告警是观测，不是验收）。",
                "4. 无法判断时记 0 并在 `verdict_note` 写一句理由；**不要因为\"看起来像高手写的\"给通过**。",
                "",
                "## 计分",
                "",
                "```bash",
                "# 单评分者",
                "skill_ab_pack.py score --pack <本目录>",
                "# 双评分者（两人各填一张表）",
                "skill_ab_pack.py score --pack <本目录> --form form.csv --form2 form-rater2.csv",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(f"built {len(cards)} cards in {out}")
    return 0


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def cohen_kappa(a: list[bool], b: list[bool]) -> float | None:
    """两个评分者的二分判定一致性。全同向（pe==1）时返回 None，表示 κ 不可算。"""
    n = len(a)
    if n == 0 or n != len(b):
        return None
    po = sum(1 for x, y in zip(a, b, strict=False) if x == y) / n
    pa = sum(a) / n
    pb = sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if pe >= 1:
        return None
    return (po - pe) / (1 - pe)


def read_manual(path: Path) -> dict[str, dict] | None:
    if not path.exists():
        return None
    manual: dict[str, dict] = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            marks = {}
            for col in ("C1", "C2", "C3"):
                raw = (row.get(col) or "").strip()
                if raw == "":
                    print(f"{path.name} 未填完：{row.get('card_id')} 的 {col} 为空")
                    return None
                marks[col] = raw == "1"
            manual[row["card_id"]] = marks
    return manual


def score(pack: Path, form: str = "form.csv", form2: str | None = None) -> int:
    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    judge = _module("audit_plan_deliverability")
    manual = read_manual(pack / form)
    if manual is None:
        return 2
    second = read_manual(pack / form2) if form2 else None
    if form2 and second is None:
        return 2

    rows = []
    for cid, meta in key.items():
        if cid not in manual:
            print(f"form.csv 缺少 {cid}")
            return 2
        plan = json.loads(Path(meta["source_file"]).read_text(encoding="utf-8")).get("plan") or ""
        auto = judge.score(plan)
        rows.append(
            {
                "card_id": cid,
                "task_id": meta["task_id"],
                "arm": meta["arm"],
                "group": "skill" if meta["arm"].endswith("_skill") else "noskill",
                "manual": manual[cid],
                "manual_pass": all(manual[cid].values()),
                "auto": {c: auto[c] for c in ("C1", "C2", "C3")},
                "auto_pass": auto["pass"],
                "judge_accepted": meta["judge_accepted"],
            }
        )

    n = len(rows)
    crit_hits = sum(
        1 for r in rows for c in ("C1", "C2", "C3") if r["manual"][c] == r["auto"][c]
    )
    groups = {}
    for g in ("noskill", "skill"):
        sub = [r for r in rows if r["group"] == g]
        m = sum(1 for r in sub if r["manual_pass"])
        a = sum(1 for r in sub if r["auto_pass"])
        lo, hi = wilson(m, len(sub))
        groups[g] = {
            "n": len(sub),
            "manual_pass": m,
            "manual_rate": round(m / len(sub), 4) if sub else 0.0,
            "manual_wilson": [round(lo, 4), round(hi, 4)],
            "auto_pass": a,
            "auto_rate": round(a / len(sub), 4) if sub else 0.0,
            "judge_pass": sum(1 for r in sub if r["judge_accepted"]),
        }

    paired = []
    for task in sorted({r["task_id"] for r in rows}):
        rel = {r["group"]: r for r in rows if r["task_id"] == task}
        if len(rel) != 2:
            continue
        paired.append(
            {
                "task_id": task,
                "noskill_manual": rel["noskill"]["manual_pass"],
                "skill_manual": rel["skill"]["manual_pass"],
                "noskill_auto": rel["noskill"]["auto_pass"],
                "skill_auto": rel["skill"]["auto_pass"],
            }
        )
    better = sum(1 for p in paired if p["skill_manual"] and not p["noskill_manual"])
    worse = sum(1 for p in paired if p["noskill_manual"] and not p["skill_manual"])
    same = len(paired) - better - worse

    payload = {
        "n_cards": n,
        "criterion_agreement": {"hits": crit_hits, "total": 3 * n, "rate": round(crit_hits / (3 * n), 4)},
        "whole_card_agreement": {
            "hits": sum(1 for r in rows if r["manual_pass"] == r["auto_pass"]),
            "total": n,
        },
        "groups": groups,
        "paired": {"n": len(paired), "skill_better": better, "skill_worse": worse, "same": same, "detail": paired},
        "rows": rows,
    }

    lines = [
        "| 组 | 卡数 | 人工通过 | 人工通过率（Wilson 95%） | 机械判据通过 | 原 rubric 判定通过 |",
        "|---|---:|---:|---|---:|---:|",
    ]
    for g, label in (("noskill", "无技能"), ("skill", "+plan-writing")):
        row = groups[g]
        lines.append(
            f"| {label} | {row['n']} | {row['manual_pass']} | {row['manual_rate']:.1%}"
            f"（{row['manual_wilson'][0]:.1%}–{row['manual_wilson'][1]:.1%}） | "
            f"{row['auto_pass']}（{row['auto_rate']:.1%}） | {row['judge_pass']} |"
        )
    lines += [
        "",
        f"- 配对（同题两臂）：{len(paired)} 对，技能组更好 {better} 对、更差 {worse} 对、持平 {same} 对。",
        f"- 人工 vs 机械：逐判据一致 {crit_hits}/{3 * n}（{crit_hits / (3 * n):.0%}），"
        f"整卡一致 {payload['whole_card_agreement']['hits']}/{n}。",
    ]

    if second is not None:
        common = [cid for cid in key if cid in manual and cid in second]
        crit_a = [manual[cid][c] for cid in common for c in ("C1", "C2", "C3")]
        crit_b = [second[cid][c] for cid in common for c in ("C1", "C2", "C3")]
        card_a = [all(manual[cid].values()) for cid in common]
        card_b = [all(second[cid].values()) for cid in common]
        crit_hit = sum(1 for x, y in zip(crit_a, crit_b, strict=False) if x == y)
        card_hit = sum(1 for x, y in zip(card_a, card_b, strict=False) if x == y)
        kappa_crit = cohen_kappa(crit_a, crit_b)
        kappa_card = cohen_kappa(card_a, card_b)
        payload["second_rater"] = {
            "form": form2,
            "n_cards": len(common),
            "criterion_agreement": {"hits": crit_hit, "total": len(crit_a), "rate": round(crit_hit / len(crit_a), 4)},
            "whole_card_agreement": {"hits": card_hit, "total": len(common)},
            "kappa_criterion": None if kappa_crit is None else round(kappa_crit, 4),
            "kappa_whole_card": None if kappa_card is None else round(kappa_card, 4),
        }

        def _fmt(value: float | None) -> str:
            return "不可算（边际全同向）" if value is None else f"{value:.2f}"

        lines += [
            f"- 双评分者（`{form}` vs `{form2}`）：逐判据一致 {crit_hit}/{len(crit_a)}，"
            f"κ = {_fmt(kappa_crit)}；整卡一致 {card_hit}/{len(common)}，κ = {_fmt(kappa_card)}。",
        ]
    text = "\n".join(lines)
    print(text)
    (pack / "agreement.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (pack / "agreement.md").write_text(text + "\n", encoding="utf-8")
    print(f"\nsaved: {pack / 'agreement.md'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="技能层对照盲评：建包与计分")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--pairs", type=int, default=5)
    b.add_argument("--arm-a", default="baseline_rubric")
    b.add_argument("--arm-b", default="baseline_rubric_skill")
    b.add_argument("--seed", type=int, default=20261215)
    s = sub.add_parser("score")
    s.add_argument("--pack", required=True)
    s.add_argument("--form", default="form.csv")
    s.add_argument("--form2", default=None, help="第二名评分者的表单（如 form-rater2.csv），给出则计双人一致率与 κ")
    args = parser.parse_args()
    if args.cmd == "build":
        return build(Path(args.root), Path(args.out), args.pairs, args.arm_a, args.arm_b, args.seed)
    return score(Path(args.pack), args.form, args.form2)


if __name__ == "__main__":
    raise SystemExit(main())
