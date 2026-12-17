"""把 experiments/results 下的 summary.json 归档成带图表的 Markdown 报告。

为什么单独一个脚本：实验记录是逐任务 JSON，散落在目录里没法直接进交付材料；
验收/答辩需要的是"同一评测集、同一审查标准下各臂的数字 + 图"。本脚本只做
汇总与作图，不重新跑模型、不改写任何原始记录。

用法：
    python iacp/scripts/build_experiment_report.py \
        --results iacp/experiments/results --out iacp/experiments/results/report.md
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ARM_LABEL = {
    "baseline": "裸模型（单次调用）",
    "direct": "直接调用 AutoGen（单 Agent）",
    "extension": "IACP 编排（规划+审查）",
    "extension_repair": "IACP 编排+自愈修订",
}
METRICS = [
    ("pass_rate", "通过率", True),
    ("first_pass_rate", "首轮通过率", True),
    ("cost_per_accepted", "单位成功任务调用数", False),
    ("model_calls_total", "模型调用总数", False),
    ("duration_seconds", "总耗时(s)", False),
]


def load_summaries(results: Path) -> list[dict]:
    out = []
    for path in sorted(results.rglob("*-summary.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        data["_path"] = str(path)
        out.append(data)
    return out


def svg_bar_chart(title: str, labels: list[str], values: list[float], suffix: str = "") -> str:
    width, height = 640, 260
    pad_left, pad_bottom, pad_top = 70, 46, 34
    plot_w = width - pad_left - 24
    plot_h = height - pad_bottom - pad_top
    vmax = max(values + [0.0001])
    bar_w = plot_w / max(1, len(values)) * 0.62
    gap = plot_w / max(1, len(values))
    bars = []
    for i, (label, value) in enumerate(zip(labels, values, strict=False)):
        h = plot_h * (value / vmax) if vmax else 0
        x = pad_left + i * gap + (gap - bar_w) / 2
        y = pad_top + plot_h - h
        bars.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" '
            f'fill="#3b82f6" rx="4"/>'
            f'<text x="{x + bar_w / 2:.1f}" y="{y - 6:.1f}" text-anchor="middle" '
            f'font-size="12" fill="#111827">{value:g}{suffix}</text>'
            f'<text x="{x + bar_w / 2:.1f}" y="{pad_top + plot_h + 20}" text-anchor="middle" '
            f'font-size="12" fill="#374151">{label}</text>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{title}">'
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>'
        f'<text x="{pad_left}" y="22" font-size="14" font-weight="600" fill="#111827">{title}</text>'
        f'<line x1="{pad_left}" y1="{pad_top + plot_h}" x2="{width - 24}" '
        f'y2="{pad_top + plot_h}" stroke="#d1d5db"/>'
        + "".join(bars)
        + "</svg>"
    )


def fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def build(results: Path, out: Path) -> Path:
    summaries = load_summaries(results)
    figures = results / "figures"
    figures.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [
        "# 对照与消融实验报告（自动生成）",
        "",
        "> 数据来源：`experiments/results/**/*-summary.json` 与逐任务记录。",
        "> 本报告只汇总实测数字；若 summary 标注了判定重算，则仅重判已保存的",
        "> 审查文本（原始值保留在 `*_original` 字段），不重新调用模型。",
        "",
    ]
    if not summaries:
        lines.append("未找到任何 summary.json。先运行 `scripts/run_experiments.py`。")
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out

    for summary in summaries:
        kind = summary.get("kind", "unknown")
        run_id = summary.get("run_id", "?")
        arms = summary.get("arms") or {}
        lines.append(f"## {kind} · {run_id}")
        lines.append("")
        lines.append(f"- 数据集版本：`{summary.get('dataset_version')}`")
        if summary.get("judge_version"):
            lines.append(f"- 评审口径：`{summary['judge_version']}`")
        rejudge = summary.get("rejudge")
        if rejudge:
            changed = rejudge.get("changed_records") or []
            lines.append(
                f"- 判定重算：`{rejudge.get('from_judge_version')}` → "
                f"`{rejudge.get('to_judge_version')}`，变动 {len(changed)} 条；"
                "只重判已保存的审查文本，未重新调用模型"
            )
            if changed:
                lines.append(
                    "  - 变动记录：" + "；".join(f"`{item}`" for item in changed)
                )
            if rejudge.get("limitations"):
                lines.append(f"  - 口径限制：{rejudge['limitations']}")
        lines.append(f"- 任务数：{summary.get('tasks_total')}")
        if summary.get("max_rounds"):
            lines.append(f"- 规划最大轮次：{summary['max_rounds']}")
        lines.append("")
        headers = ["臂"] + [label for _, label, _ in METRICS]
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("|" + "|".join(["---"] * len(headers)) + "|")
        for arm, metrics in arms.items():
            row = [ARM_LABEL.get(arm, arm)] + [fmt(metrics.get(key)) for key, _, _ in METRICS]
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
        if summary.get("repair"):
            repair = summary["repair"]
            lines.append(
                f"- 自愈重试：首轮被拒 {repair['repaired']} 个，修订后通过 "
                f"{repair['recovered']} 个（恢复率 {fmt(repair['recovery_rate'])}）"
            )
            lines.append("")

        labels = [ARM_LABEL.get(arm, arm) for arm in arms]
        pass_values = [float((m or {}).get("pass_rate") or 0) for m in arms.values()]
        cost_values = [float((m or {}).get("cost_per_accepted") or 0) for m in arms.values()]
        pass_svg = figures / f"{kind}-{run_id}-pass-rate.svg"
        cost_svg = figures / f"{kind}-{run_id}-cost.svg"
        pass_svg.write_text(svg_bar_chart("通过率", labels, pass_values), encoding="utf-8")
        cost_svg.write_text(
            svg_bar_chart("单位成功任务模型调用数（越低越好）", labels, cost_values),
            encoding="utf-8",
        )
        lines.append(f"![通过率](figures/{pass_svg.name})")
        lines.append("")
        lines.append(f"![成本](figures/{cost_svg.name})")
        lines.append("")

        # 逐任务矩阵：只看汇总容易把"哪类任务翻车"藏起来。
        record_dir = Path(summary["_path"]).parent
        records: list[dict] = []
        for path in sorted(record_dir.glob("*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if item.get("run_id") == run_id and item.get("arm"):
                records.append(item)
        if records:
            task_ids = sorted({r.get("task_id", "?") for r in records})
            arms_order = list(arms)
            lines.append("### 逐任务结果")
            lines.append("")
            lines.append("| 任务 | " + " | ".join(ARM_LABEL.get(a, a) for a in arms_order) + " |")
            lines.append("|" + "|".join(["---"] * (len(arms_order) + 1)) + "|")
            for task_id in task_ids:
                cells = []
                for arm in arms_order:
                    rec = next(
                        (r for r in records if r.get("task_id") == task_id and r.get("arm") == arm),
                        None,
                    )
                    if rec is None:
                        cells.append("—")
                    elif rec.get("error"):
                        cells.append("错误")
                    else:
                        cells.append("通过" if rec.get("accepted", rec.get("structure_passed")) else "未通过")
                lines.append(f"| `{task_id}` | " + " | ".join(cells) + " |")
            lines.append("")
            repair_records = [
                r
                for r in records
                if r.get("arm") == "extension_repair" and r.get("repaired")
            ]
            if repair_records and not summary.get("repair"):
                recovered = sum(1 for r in repair_records if r.get("accepted"))
                lines.append(
                    f"自愈重试（按记录重算）：首轮被拒 {len(repair_records)} 个，"
                    f"修订后通过 {recovered} 个（恢复率 "
                    f"{recovered / len(repair_records):.3f}）"
                )
                lines.append("")
            failures = [
                r
                for r in records
                if not r.get("error")
                and not r.get("accepted", r.get("structure_passed"))
            ]
            if failures:
                lines.append("未通过样例（审查意见节选）：")
                lines.append("")
                for rec in failures[:8]:
                    if rec.get("error"):
                        note = str(rec["error"])[:160]
                    elif rec.get("review"):
                        note = str(rec["review"])[:160].replace("\n", " ")
                    else:
                        missing = [
                            name
                            for name, found in (rec.get("structure") or {})
                            .get("sections_found", {})
                            .items()
                            if not found
                        ]
                        note = (
                            "缺少章节：" + "、".join(missing)
                            if missing
                            else "确定性结构检查未通过"
                        )
                    lines.append(f"- `{rec.get('task_id')}` / {ARM_LABEL.get(rec['arm'], rec['arm'])}：{note}")
                lines.append("")

    lines.extend(
        [
            "## 结论写法（避免过度声称）",
            "",
            "- 只有 `pass_rate` 与 `first_pass_rate` 上 extension ≥ direct 且"
            " `cost_per_accepted` 不高于 direct，才能说“IACP 编排优于直接调框架”。",
            "- 四层知识体系、竞速、断路器属于运行时机制，本报告不覆盖其性能收益；"
            "它们的行为证据在 `README 附录 A`，不应与规划质量混写。",
            "- 若数字不支持上述结论，应如实写“未观察到显著优势”，并把它列为局限。",
            "",
        ]
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="生成实验报告与 SVG 图")
    parser.add_argument(
        "--results",
        default=str(Path(__file__).resolve().parents[1] / "experiments" / "results"),
    )
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    results = Path(args.results)
    out = Path(args.out) if args.out else results / "report.md"
    path = build(results, out)
    print(f"[report] {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
