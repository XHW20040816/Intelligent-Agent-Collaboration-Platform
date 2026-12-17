"""技能层诊断（离线，不调模型）：把"技能有没有用"拆成可测的两问。

问题来源：实验里 `baseline_rubric` 在主基座上已 1.000，`baseline_rubric_skill`
却只有 0.933，"技能层无效"的结论建立在一个已经饱和的指标上。本脚本不重新跑模型，
只在既有原始记录上补算第二口径，看技能到底改变了什么：

1. **通过率口径**（原判据）：配对 McNemar——技能是否让方案更"可接受"。
2. **依从度口径**（新增）：方案是否按技能契约写全"阶段—目标—关键机制—验收口径"。
   通过率饱和时，这是唯一能分辨"技能被遵守/没被遵守"的量。

用法：
    cd iacp/backend && python ../scripts/skill_layer_diagnose.py \
        --results ../experiments/results/planning-v8-flash \
        --out ../experiments/results/skill-layer-diagnosis
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_ARMS = ("baseline", "baseline_rubric", "baseline_rubric_skill", "baseline_skill_only")
_ARM_SUFFIX = re.compile(r"-(?P<arm>[a-z_]+)\.json$")


def _arm_of(path: Path) -> str | None:
    match = _ARM_SUFFIX.search(path.name)
    return match.group("arm") if match else None


def _task_of(path: Path, arm: str) -> str:
    return path.name[: -len(f"-{arm}.json")]


def load_records(root: Path, arms: tuple[str, ...] = DEFAULT_ARMS) -> dict[str, dict[str, dict]]:
    """{arm: {task_id: 记录}}；同一任务重复出现（多 rep）时取第一次。"""
    out: dict[str, dict[str, dict]] = {a: {} for a in arms}
    for path in sorted(root.rglob("*.json")):
        arm = _arm_of(path)
        if arm not in out:
            continue
        task = _task_of(path, arm)
        if task in out[arm]:
            continue
        try:
            out[arm][task] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
    return out


def _adherence(record: dict) -> dict:
    from harness.planning import judge_skill_adherence

    return record.get("skill_adherence") or judge_skill_adherence(record.get("plan", ""))


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def summarize_arm(records: dict[str, dict]) -> dict:
    from app.core.experiment_stats import wilson_interval

    n = len(records)
    passed = sum(1 for r in records.values() if r.get("accepted"))
    adherence = [_adherence(r)["score"] for r in records.values()]
    chars = [len(str(r.get("plan") or "")) for r in records.values()]
    digits = [_adherence(r)["digits"] for r in records.values()]
    ci = [round(v, 4) for v in wilson_interval(passed, n)]
    return {
        "n": n,
        "accepted": passed,
        "accept_rate": round(passed / n, 4) if n else 0.0,
        "accept_ci95": ci,
        "adherence_mean": _mean(adherence),
        "chars_mean": int(_mean(chars)),
        "digits_per_1k_chars": round(
            sum(d for d in digits) * 1000 / sum(chars), 2
        ) if sum(chars) else 0.0,
        "with_skill_block": sum(1 for r in records.values() if r.get("skill_block_chars")),
    }


def compare(records: dict[str, dict[str, dict]], base: str, treat: str) -> dict | None:
    """配对比较：同任务上 base 与 treat 的通过率差、依从度差与判别一致性。"""
    from app.core.experiment_stats import mcnemar_exact

    left, right = records.get(base) or {}, records.get(treat) or {}
    shared = sorted(set(left) & set(right))
    if not shared:
        return None
    only_base = only_treat = 0
    adherence_only_base = adherence_only_treat = 0
    same_accept_diff_form = 0
    for task in shared:
        a, b = left[task], right[task]
        pa, pb = bool(a.get("accepted")), bool(b.get("accepted"))
        if pa and not pb:
            only_base += 1
        elif pb and not pa:
            only_treat += 1
        elif pa and pb:
            # 通过率看不出的差别：都通过，但形态不同——技能到底改了没有
            if _adherence(a)["score"] != _adherence(b)["score"]:
                same_accept_diff_form += 1
        sa, sb = _adherence(a)["score"], _adherence(b)["score"]
        if sa > sb:
            adherence_only_base += 1
        elif sb > sa:
            adherence_only_treat += 1
    return {
        "paired_tasks": len(shared),
        "pass_rate_base": _mean([1.0 if left[t].get("accepted") else 0.0 for t in shared]),
        "pass_rate_treat": _mean([1.0 if right[t].get("accepted") else 0.0 for t in shared]),
        "discordant_base_only": only_base,
        "discordant_treat_only": only_treat,
        "mcnemar_p_on_pass": round(mcnemar_exact(only_base, only_treat), 6),
        "adherence_base": _mean([_adherence(left[t])["score"] for t in shared]),
        "adherence_treat": _mean([_adherence(right[t])["score"] for t in shared]),
        "adherence_delta": round(
            _mean([_adherence(right[t])["score"] for t in shared])
            - _mean([_adherence(left[t])["score"] for t in shared]),
            4,
        ),
        "adherence_discordant_base_only": adherence_only_base,
        "adherence_discordant_treat_only": adherence_only_treat,
        "adherence_mcnemar_p": round(mcnemar_exact(adherence_only_base, adherence_only_treat), 6),
        "same_accept_but_form_changed": same_accept_diff_form,
    }


def diagnose(root: Path, arms: tuple[str, ...], pairs: list[tuple[str, str]]) -> dict:
    records = load_records(root, arms)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "results_dir": str(root),
        "arms": {arm: summarize_arm(recs) for arm, recs in records.items() if recs},
        "comparisons": {},
    }
    for base, treat in pairs:
        row = compare(records, base, treat)
        if row:
            report["comparisons"][f"{base} → {treat}"] = row
    return report


def _verdict(report: dict) -> list[str]:
    """把数字翻译成结论，避免"p>0.05 所以没用"这种误读。"""
    lines: list[str] = []
    for name, row in report["comparisons"].items():
        if row["pass_rate_base"] >= 0.999:
            lines.append(
                f"- {name}：基线已 {row['pass_rate_base']:.3f} 饱和，通过率差值 "
                f"{row['pass_rate_treat'] - row['pass_rate_base']:+.3f} 不构成『技能无效』的证据，"
                f"只说明判据没有余量。"
            )
        if row["mcnemar_p_on_pass"] < 0.05:
            direction = "改善" if row["discordant_treat_only"] > row["discordant_base_only"] else "恶化"
            lines.append(
                f"- {name}：通过率方向显著{direction}"
                f"（{row['discordant_treat_only']} 增 / {row['discordant_base_only']} 减，"
                f"p={row['mcnemar_p_on_pass']:.4f}）。"
            )
        if row["adherence_mcnemar_p"] < 0.05:
            direction = "提高" if row["adherence_treat"] > row["adherence_base"] else "降低"
            lines.append(
                f"- {name}：依从度显著{direction}（{row['adherence_base']:.3f} → "
                f"{row['adherence_treat']:.3f}，p={row['adherence_mcnemar_p']:.4f}），"
                f"其中 {row['same_accept_but_form_changed']} 个任务是『都通过但形态被改变』。"
            )
        elif abs(row["adherence_delta"]) < 1e-9:
            lines.append(f"- {name}：依从度无差别（{row['adherence_base']:.3f}），技能未带来可测的形态变化。")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="技能层诊断（离线，不调模型）")
    parser.add_argument("--results", action="append", required=True, help="结果目录，可多次指定")
    parser.add_argument(
        "--out",
        default=str(BACKEND_DIR.parent / "experiments" / "results" / "skill-layer-diagnosis"),
    )
    parser.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    args = parser.parse_args()

    arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    pairs = [
        ("baseline", "baseline_rubric"),
        ("baseline", "baseline_skill_only"),
        ("baseline_rubric", "baseline_rubric_skill"),
    ]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    all_reports: dict[str, dict] = {}
    md: list[str] = ["# 技能层诊断：为什么规范层有效而技能层无效", ""]
    md.append(f"生成时间：{datetime.now(timezone.utc).isoformat()}　（离线复算，未调用模型）")
    md.append("")
    for root_str in args.results:
        root = Path(root_str)
        if not root.exists():
            print(f"跳过（不存在）：{root}")
            continue
        report = diagnose(root, arms, pairs)
        all_reports[root.name] = report
        md.append(f"## {root.name}")
        md.append("")
        md.append("| 臂 | n | 通过率 | 通过率 95%CI | 依从度 | 平均字符 | 数字密度/千字 |")
        md.append("| --- | --- | --- | --- | --- | --- | --- |")
        for arm, row in report["arms"].items():
            md.append(
                f"| {arm} | {row['n']} | {row['accept_rate']:.3f} | "
                f"[{row['accept_ci95'][0]:.3f}, {row['accept_ci95'][1]:.3f}] | "
                f"{row['adherence_mean']:.3f} | {row['chars_mean']} | {row['digits_per_1k_chars']} |"
            )
        md.append("")
        md.extend(_verdict(report))
        md.append("")

    (out_dir / "report.json").write_text(
        json.dumps(all_reports, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    print(f"\n写入 {out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
