"""组件归因表：把同一批落盘方案拆成"接受率 / 缺陷数 / 机制具体度 / 成本"四个可核验面。

为什么单独写：`aggregate_experiments.py` 只给二值通过率与配对 CI，而二值在强基座上
会饱和（rubric 臂 1.000），无法承载"技能带来了什么"的问题。本脚本不引入新模型调用，
只对已落盘记录做重新聚合，指标定义在文件内固定：

- 接受率：record.accepted（judge_plan_acceptance ∧ judge_plan_structure）
- 缺陷数：评审 verdict.blockers 的条数（同一位评审模型给出，越低越好）
- 机制具体度：grade_plan_mechanisms.score_plan 的四维均值（0–1）
- 参数密度：带量纲参数个数 / 千字
- 无产出：方案为空（模型失败或输出被截空），单独计数，不进均值
- 期望可用分：接受率 × 机制具体度，即"一个任务平均能拿到多少可直接执行的方案"

用法：
    python scripts/attribute_components.py --root <results 目录> [--out <json>]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from pathlib import Path

from grade_plan_mechanisms import score_plan

BOOTSTRAP = 2000
SEED = 20261214

# 相邻臂的配对：每条边只改一个组件，便于逐组件归因
EDGES = (
    ("baseline", "baseline_rubric", "规范层(rubric)"),
    ("baseline_rubric", "baseline_rubric_skill", "技能层(skill)"),
    ("baseline_rubric_skill", "extension_skill", "审查回路(multi-agent loop)"),
    ("extension_skill", "extension_mixed_skill", "模型混合(model mix)"),
    ("baseline_rubric", "extension_mixed_skill", "三件套合计"),
)


def load_records(root: Path) -> tuple[list[dict], dict[str, str]]:
    rows: list[dict] = []
    errors: dict[str, str] = {}
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue  # 补格临时目录：记录已按原 run_id 写回主目录，重复计入会双算
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not rec.get("arm") or not rec.get("task_id"):
            continue  # 分片汇总文件与被截断的中间文件不是实验记录
        plan = rec.get("plan") or ""
        review_raw = rec.get("review")
        review: dict = {}
        if isinstance(review_raw, str) and review_raw:
            try:
                review = json.loads(review_raw)
            except json.JSONDecodeError:
                review = {}
        elif isinstance(review_raw, dict):
            review = review_raw
        if rec.get("error"):
            # 基础设施失败（402 欠费 / 429 限流 / 5xx）不是质量信号：计入"缺格"，
            # 不进任何均值与配对；否则会把余额耗尽记成"该臂方案更差"。
            errors[path.name] = str(rec.get("error"))[:160]
            continue
        mech = score_plan(plan)
        # 角色级用量：混合臂把"审查"放到便宜档，这里量化"旗舰模型承担的字数占比"，
        # 它比调用次数更能反映成本结构（审查要读全文，prompt 才是大头）。
        role_models = rec.get("role_models") or {}
        role_usage = rec.get("role_usage") or {}
        flagship_chars = 0
        total_chars = 0
        for role, usage in role_usage.items():
            if not isinstance(usage, dict):
                continue
            chars = int(usage.get("prompt_chars") or 0) + int(usage.get("completion_chars") or 0)
            total_chars += chars
            if "pro" in str(role_models.get(role, "")).lower():
                flagship_chars += chars
        rows.append(
            {
                "run_id": str(rec.get("run_id") or path.stem),
                "task_id": str(rec.get("task_id") or ""),
                "arm": str(rec.get("arm") or ""),
                "accepted": bool(rec.get("accepted")),
                "empty": not plan.strip(),
                "chars": len(plan.strip()),
                "blockers": len(review.get("blockers") or []),
                "has_review": bool(review),
                "mech": mech["score"],
                "numbers_per_1k": mech["numbers_per_1k"],
                "dims": mech["dimensions"],
                "calls": int((rec.get("usage") or {}).get("model_calls") or 0),
                "duration": float(rec.get("duration_seconds") or 0.0),
                "error": False,
                "flagship_chars": flagship_chars,
                "role_chars": total_chars,
            }
        )
    return rows, errors


def summarize(rows: list[dict]) -> dict[str, dict]:
    arms: dict[str, dict] = {}
    for arm in sorted({r["arm"] for r in rows}):
        sub = [r for r in rows if r["arm"] == arm]
        produced = [r for r in sub if not r["empty"]]
        judged = [r for r in sub if r["has_review"]]
        accept = statistics.fmean([1.0 if r["accepted"] else 0.0 for r in sub]) if sub else 0.0
        mech = statistics.fmean([r["mech"] for r in produced]) if produced else 0.0
        arms[arm] = {
            "n": len(sub),
            "accept_rate": round(accept, 4),
            "no_output": sum(1 for r in sub if r["empty"]),
            "mech_mean": round(mech, 4),
            "mech_mean_all": round(
                statistics.fmean([r["mech"] for r in sub]) if sub else 0.0, 4
            ),
            "blockers_mean": round(
                statistics.fmean([r["blockers"] for r in judged]) if judged else 0.0, 2
            ),
            "numbers_per_1k": round(
                statistics.fmean([r["numbers_per_1k"] for r in produced]) if produced else 0.0, 2
            ),
            "chars_mean": round(
                statistics.fmean([r["chars"] for r in produced]) if produced else 0.0, 0
            ),
            "calls_mean": round(statistics.fmean([r["calls"] for r in sub]) if sub else 0.0, 2),
            "seconds_mean": round(
                statistics.fmean([r["duration"] for r in sub]) if sub else 0.0, 1
            ),
            "expected_usable": round(accept * mech, 4),
            "chars_per_success": round(
                sum(r["chars"] for r in sub) / max(1, sum(1 for r in sub if r["accepted"])), 0
            ),
            "flagship_share": round(
                sum(r["flagship_chars"] for r in sub) / max(1, sum(r["role_chars"] for r in sub)), 4
            ),
        }
    return arms


def _per_task(rows: list[dict], arm: str, key: str) -> dict[tuple[str, str], float]:
    out: dict[tuple[str, str], list[float]] = {}
    for r in rows:
        if r["arm"] != arm:
            continue
        if key == "expected_usable":
            val = (1.0 if r["accepted"] else 0.0) * r["mech"]
        elif key == "blockers":
            if not r["has_review"]:
                continue
            val = float(r["blockers"])
        else:
            val = float(r[key])
        out.setdefault((r["run_id"], r["task_id"]), []).append(val)
    return {k: statistics.fmean(v) for k, v in out.items()}


def paired(rows: list[dict], a: str, b: str, key: str) -> dict:
    left = _per_task(rows, a, key)
    right = _per_task(rows, b, key)
    shared = sorted(set(left) & set(right))
    diffs = [right[k] - left[k] for k in shared]
    if not diffs:
        return {"tasks": 0, "mean_diff": None, "ci": None, "win": 0, "lose": 0, "tie": 0}
    rnd = random.Random(SEED)
    boots = []
    for _ in range(BOOTSTRAP):
        sample = [diffs[rnd.randrange(len(diffs))] for _ in diffs]
        boots.append(statistics.fmean(sample))
    boots.sort()
    lo = boots[int(0.025 * BOOTSTRAP)]
    hi = boots[int(0.975 * BOOTSTRAP) - 1]
    eps = 1e-9
    return {
        "tasks": len(diffs),
        "mean_diff": round(statistics.fmean(diffs), 4),
        "ci": [round(lo, 4), round(hi, 4)],
        "win": sum(1 for d in diffs if d > eps),
        "lose": sum(1 for d in diffs if d < -eps),
        "tie": sum(1 for d in diffs if abs(d) <= eps),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--label", default="")
    args = ap.parse_args()

    root = Path(args.root)
    rows, errors = load_records(root)
    if not rows:
        print(f"no records under {root}")
        return 1
    arms = summarize(rows)
    edges = []
    for a, b, comp in EDGES:
        if a in arms and b in arms:
            edges.append(
                {
                    "component": comp,
                    "from": a,
                    "to": b,
                    "expected_usable": paired(rows, a, b, "expected_usable"),
                    "blockers": paired(rows, a, b, "blockers"),
                    "mech": paired(rows, a, b, "mech"),
                }
            )
    payload = {
        "root": str(root),
        "label": args.label,
        "records": len(rows),
        "excluded_infra_failures": {
            "count": len(errors),
            "sample": list(errors.items())[:3],
        },
        "arms": arms,
        "edges": edges,
        "notes": [
            "expected_usable = 接受率 × 机制具体度，空方案计 0（未产出等于不可用）",
            "blockers 为评审 verdict.blockers 条数，越小越好",
            "机制具体度为固定正则离线分，只测'写明了什么'，不测'写得对不对'",
            "配对按 (run_id, task_id) 聚类，bootstrap 2000 次，种子固定可复算",
        ],
    }
    out = Path(args.out) if args.out else root / "component-attribution.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"records={len(rows)} excluded_infra={len(errors)}")
    print("| 臂 | 有效格 | 接受率 | 无产出 | 缺陷数 | 机制具体度 | 参数密度 | 期望可用分 | 调用数 | 旗舰占比 | 耗时s |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for arm, v in arms.items():
        print(
            f"| {arm} | {v['n']} | {v['accept_rate']:.3f} | {v['no_output']} | "
            f"{v['blockers_mean']:.2f} | {v['mech_mean']:.3f} | {v['numbers_per_1k']:.2f} | "
            f"{v['expected_usable']:.3f} | {v['calls_mean']:.2f} | {v['flagship_share']:.0%} | "
            f"{v['seconds_mean']:.0f} |"
        )
    print()
    print("| 组件 | 比较 | 任务数 | 期望可用分 Δ | CI | 胜/负/平 | 缺陷数 Δ | 机制 Δ |")
    print("|---|---|---:|---:|---|---:|---:|---:|")
    for e in edges:
        u, bl, mc = e["expected_usable"], e["blockers"], e["mech"]
        ci = f"[{u['ci'][0]:+.3f}, {u['ci'][1]:+.3f}]" if u["ci"] else "-"
        ud = f"{u['mean_diff']:+.3f}" if u["mean_diff"] is not None else "-"
        bld = f"{bl['mean_diff']:+.2f}" if bl["mean_diff"] is not None else "-"
        mcd = f"{mc['mean_diff']:+.3f}" if mc["mean_diff"] is not None else "-"
        print(
            f"| {e['component']} | {e['from']} → {e['to']} | {u['tasks']} | {ud} | {ci} | "
            f"{u['win']}/{u['lose']}/{u['tie']} | {bld} | {mcd} |"
        )
    print(f"\nsaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
