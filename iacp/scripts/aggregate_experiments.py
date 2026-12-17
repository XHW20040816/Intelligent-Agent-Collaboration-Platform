"""聚合多分片、多重复的规划实验，输出均值/方差/置信区间与配对差异。

输入目录结构（由 run_experiments.py --repeat/--shard-count 生成）：
    results/planning-v4/rep-1/shard-1/planning-*.json
    results/planning-v4/rep-2/shard-1/planning-*.json
    ...
每个 JSON 是单任务单臂的原始记录（含 arm / task_id / accepted）。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
from collections import defaultdict
from pathlib import Path

BOOTSTRAP_ROUNDS = 2000
BOOTSTRAP_SEED = 20261209


def wilson_ci(passed: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 0.0)
    p = passed / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[index]


def bootstrap_task_ci(
    task_means: dict[str, float], rounds: int = BOOTSTRAP_ROUNDS
) -> tuple[float, float] | None:
    if len(task_means) < 2:
        return None
    rng = random.Random(BOOTSTRAP_SEED)
    tasks = list(task_means)
    means = []
    for _ in range(rounds):
        sample = [task_means[rng.choice(tasks)] for _ in tasks]
        means.append(sum(sample) / len(sample))
    return (_percentile(means, 0.025), _percentile(means, 0.975))


def _repetition_of(path: Path) -> int:
    match = re.search(r"rep-(\d+)", str(path))
    return int(match.group(1)) if match else 1


def collect_records(root: Path) -> list[dict]:
    records = []
    for path in root.rglob("planning-*.json"):
        if path.name.endswith("-summary.json") or path.name == "run-meta.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or "arm" not in data or "task_id" not in data:
            continue
        if "accepted" not in data:
            continue
        data["_repetition"] = _repetition_of(path)
        records.append(data)
    return records


def collect_meta(root: Path) -> dict:
    metas = []
    for path in root.rglob("run-meta.json"):
        try:
            metas.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    if not metas:
        return {}
    return {
        "models": sorted({str(m.get("model") or "") for m in metas if m.get("model")}),
        "dataset_versions": sorted(
            {str(m.get("dataset_version") or "") for m in metas if m.get("dataset_version")}
        ),
        "repeats": max(int(m.get("repeat") or 1) for m in metas),
        "shards": max(int(m.get("shard_count") or 1) for m in metas),
        "runs": len(metas),
    }


def arm_stats(records: list[dict], arm: str) -> dict:
    rows = [r for r in records if r["arm"] == arm]
    if not rows:
        return {}
    runs = len(rows)
    passed = sum(1 for r in rows if r.get("accepted"))
    by_rep: dict[int, list[dict]] = defaultdict(list)
    by_task: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_rep[row["_repetition"]].append(row)
        by_task[row["task_id"]].append(row)

    rep_rates = [
        sum(1 for r in items if r.get("accepted")) / len(items)
        for items in by_rep.values()
        if items
    ]
    task_means = {
        task: sum(1 for r in items if r.get("accepted")) / len(items)
        for task, items in by_task.items()
    }
    mean_rep_rate = statistics.mean(rep_rates) if rep_rates else 0.0
    std_rep_rate = statistics.stdev(rep_rates) if len(rep_rates) > 1 else 0.0
    calls = sum(int((r.get("usage") or {}).get("model_calls") or 0) for r in rows)
    lo, hi = wilson_ci(passed, runs)
    cluster = bootstrap_task_ci(task_means)
    return {
        "arm": arm,
        "runs": runs,
        "passed": passed,
        "pass_rate": round(passed / runs, 4),
        "mean_repetition_pass_rate": round(mean_rep_rate, 4),
        "std_repetition_pass_rate": round(std_rep_rate, 4),
        "variance_repetition_pass_rate": round(std_rep_rate**2, 6),
        "repetition_pass_rates": {str(k): round(v, 4) for k, v in sorted(
            (rep, sum(1 for r in items if r.get("accepted")) / len(items))
            for rep, items in by_rep.items()
            if items
        )},
        "wilson_95": [round(lo, 4), round(hi, 4)],
        "task_cluster_bootstrap_95": (
            [round(cluster[0], 4), round(cluster[1], 4)] if cluster else None
        ),
        "model_calls_total": calls,
        "cost_per_accepted": round(calls / passed, 3) if passed else None,
        "task_means": {task: round(value, 4) for task, value in sorted(task_means.items())},
    }


def paired_diff(records: list[dict], arm_a: str, arm_b: str) -> dict:
    a: dict[str, list[dict]] = defaultdict(list)
    b: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        if row["arm"] == arm_a:
            a[row["task_id"]].append(row)
        elif row["arm"] == arm_b:
            b[row["task_id"]].append(row)
    shared = sorted(set(a) & set(b))
    if not shared:
        return {}
    diffs = []
    wins = losses = ties = 0
    for task in shared:
        rate_a = sum(1 for r in a[task] if r.get("accepted")) / len(a[task])
        rate_b = sum(1 for r in b[task] if r.get("accepted")) / len(b[task])
        diff = rate_a - rate_b
        diffs.append(diff)
        if diff > 0:
            wins += 1
        elif diff < 0:
            losses += 1
        else:
            ties += 1
    mean_diff = statistics.mean(diffs)
    std_diff = statistics.stdev(diffs) if len(diffs) > 1 else 0.0
    rng = random.Random(BOOTSTRAP_SEED)
    boot = []
    for _ in range(BOOTSTRAP_ROUNDS):
        sample = [diffs[rng.randrange(len(diffs))] for _ in diffs]
        boot.append(sum(sample) / len(sample))
    return {
        "comparison": f"{arm_a} - {arm_b}",
        "tasks": len(shared),
        "mean_diff": round(mean_diff, 4),
        "std_diff": round(std_diff, 4),
        "bootstrap_95": [round(_percentile(boot, 0.025), 4), round(_percentile(boot, 0.975), 4)],
        "wins": wins,
        "losses": losses,
        "ties": ties,
    }


def render_markdown(result: dict) -> str:
    lines = [
        "# 规划实验聚合结果",
        "",
        f"- 数据集：{', '.join(result['meta'].get('dataset_versions') or ['unknown'])}",
        f"- 模型：{', '.join(result['meta'].get('models') or ['unknown'])}",
        f"- 重复次数：{result['meta'].get('repeats', 1)}",
        f"- 分片数：{result['meta'].get('shards', 0)}",
        "",
        "| 臂 | 运行数 | 总通过率 | 重复均值 ± 标准差 | 方差 | Wilson 95% CI | 任务聚类 Bootstrap 95% CI | 单位成功调用 |",
        "|---|---:|---:|---:|---:|---|---|---:|",
    ]
    for arm in result["arms"]:
        s = result["arms"][arm]
        cluster = s.get("task_cluster_bootstrap_95")
        lines.append(
            "| {arm} | {runs} | {rate:.3f} | {mean:.3f} ± {std:.3f} | {var:.4f} | "
            "[{wlo:.3f}, {whi:.3f}] | {cluster} | {cost} |".format(
                arm=arm,
                runs=s["runs"],
                rate=s["pass_rate"],
                mean=s["mean_repetition_pass_rate"],
                std=s["std_repetition_pass_rate"],
                var=s["variance_repetition_pass_rate"],
                wlo=s["wilson_95"][0],
                whi=s["wilson_95"][1],
                cluster=(
                    f"[{cluster[0]:.3f}, {cluster[1]:.3f}]" if cluster else "n/a"
                ),
                cost=s["cost_per_accepted"] if s["cost_per_accepted"] is not None else "n/a",
            )
        )
    lines += ["", "## 配对差异（以任务为单位，重复取均值）", ""]
    lines.append("| 对比 | 任务数 | 均值差 | 标准差 | Bootstrap 95% CI | 胜/负/平 |")
    lines.append("|---|---:|---:|---:|---|---|")
    for item in result["paired"]:
        lines.append(
            "| {c} | {n} | {d:+.3f} | {s:.3f} | [{lo:+.3f}, {hi:+.3f}] | {w}/{l}/{t} |".format(
                c=item["comparison"],
                n=item["tasks"],
                d=item["mean_diff"],
                s=item["std_diff"],
                lo=item["bootstrap_95"][0],
                hi=item["bootstrap_95"][1],
                w=item["wins"],
                l=item["losses"],
                t=item["ties"],
            )
        )
    lines += [
        "",
        "> 说明：重复运行不是独立样本，Wilson CI 偏窄；任务聚类 Bootstrap 以任务为重采样单位，",
        "> 更适合作为对外引用的区间。配对差异为同任务同重复下的均值差，不等于因果效应。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    root = Path(args.root)
    records = collect_records(root)
    if not records:
        print(f"未找到实验记录: {root}")
        return 1
    arms = sorted({r["arm"] for r in records})
    result = {
        "root": str(root),
        "meta": collect_meta(root),
        "arms": {arm: arm_stats(records, arm) for arm in arms},
        "paired": [],
    }
    for pair in (
        # 归因阶梯（每一条只差一个组件，配对才可解释）
        ("baseline_rubric", "baseline"),
        ("baseline_rubric_skill", "baseline_rubric"),
        ("extension_skill", "baseline_rubric_skill"),
        ("extension_mixed_skill", "extension_skill"),
        ("extension_mixed_skill", "baseline_rubric_skill"),
        ("extension", "baseline_rubric"),
        ("extension", "baseline"),
    ):
        if pair[0] in arms and pair[1] in arms:
            item = paired_diff(records, *pair)
            if item:
                result["paired"].append(item)
    out = Path(args.out) if args.out else root / "aggregate-summary"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    out.with_suffix(".md").write_text(render_markdown(result), encoding="utf-8")
    print(render_markdown(result))
    print(f"saved: {out.with_suffix('.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
