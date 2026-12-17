"""方案"机制具体度"离线评分：固定规则、不调用模型、可复算。

为什么需要它：二值判定（四维是否覆盖）在强基座上会饱和——rubric 臂已达
1.000，之后任何组件都没有可提升的空间，增量被天花板吃掉。本脚本按固定
正则统计"机制是否被写明、是否带参数"，给出 0–1 的连续分，让"规范 / 技能 /
审查回路"的差别能在同一批落盘方案上显示出来。

口径声明（写进产物，避免过度解读）：
- 只测"写明了什么"，不测"写得对不对"；关键词命中不等于方案可实现。
- 规则表在文件内固定，任何一轮实验都用同一张表，不随结果调整。
"""

from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path

DIMENSIONS: dict[str, tuple[str, ...]] = {
    "data_consistency": (
        r"唯一(约束|索引)",
        r"联合唯一",
        r"事务(边界|隔离|提交)",
        r"行锁|乐观锁|悲观锁|版本号|CAS",
        r"对账",
        r"分布式锁|选主|租约",
        r"两阶段|2PC|Saga|TCC",
        r"分库|分表|分区键",
    ),
    "idempotency": (
        r"幂等(键|表|记录|号)",
        r"去重(表|记录|键|窗口)",
        r"唯一索引|唯一约束",
        r"ON\s*CONFLICT|upsert|UPSERT",
        r"请求(指纹|ID)|业务流水号",
        r"TTL|过期时间",
    ),
    "failure_handling": (
        r"超时[^。；\n]{0,10}\d",
        r"重试[^。；\n]{0,8}\d|重试\s*\d",
        r"指数退避|退避|backoff",
        r"熔断|circuit\s*break",
        r"降级|兜底|fallback",
        r"补偿|回滚|冲正",
        r"死信|DLQ",
        r"限流[^。；\n]{0,8}\d|令牌桶|漏桶",
    ),
    "observability": (
        r"P9\d|P99|P95",
        r"QPS|TPS|吞吐|时延|延迟",
        r"告警[^。；\n]{0,12}\d|阈值",
        r"指标|metric|Prometheus|Grafana|看板",
        r"日志[^。；\n]{0,8}(字段|采集)|结构化日志",
        r"trace|链路追踪|span",
        r"成功率|错误率",
    ),
}

# 带量纲的具体参数：3s / 5 次 / 99.9% / 10 万条。参数密度是"可执行"的弱代理。
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:ms|s|秒|分钟|min|次|%|条|万|QPS|rps|RPS|天|小时)")
# 每个维度命中 3 组不同规则即记满分：再多加同类词不再加分，避免堆字数取胜。
SATURATE_AT = 3


def score_plan(plan: str) -> dict:
    text = plan or ""
    per_dim: dict[str, float] = {}
    hits: dict[str, int] = {}
    for dim, patterns in DIMENSIONS.items():
        matched = [p for p in patterns if re.search(p, text)]
        hits[dim] = len(matched)
        per_dim[dim] = round(min(1.0, len(matched) / SATURATE_AT), 4)
    total = round(sum(per_dim.values()) / len(per_dim), 4)
    per_k = len(NUMBER_RE.findall(text)) / max(1, len(text)) * 1000
    return {
        "score": total,
        "dimensions": per_dim,
        "hits": hits,
        "numbers_per_1k": round(per_k, 3),
        "chars": len(text),
    }


def load_records(root: Path) -> list[dict]:
    rows = []
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue  # 补格临时目录：记录已按原 run_id 写回主目录，重复计入会双算
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 坏文件跳过，不影响其余记录
            continue
        if "arm" not in rec or "task_id" not in rec:
            continue
        plan_text = str(rec.get("plan") or "")
        graded = score_plan(plan_text)
        rows.append(
            {
                "arm": rec["arm"],
                "task_id": rec["task_id"],
                "run_id": rec.get("run_id", ""),
                "accepted": bool(rec.get("accepted")),
                "rounds": rec.get("rounds"),
                # 空方案不是"机制写得差"，而是"根本没产出"：单独计数，
                # 否则会把模型失败的 0 分混进密度均值，把结论带偏。
                "empty": not plan_text.strip(),
                "chars": graded["chars"],
                "score": graded["score"],
                "dimensions": graded["dimensions"],
                "hits": graded["hits"],
                "numbers_per_1k": graded["numbers_per_1k"],
                "file": str(path.relative_to(root)),
            }
        )
    return rows


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def bootstrap_ci(diffs: list[float], rounds: int = 2000, seed: int = 20261214) -> list[float]:
    if not diffs:
        return [0.0, 0.0]
    rng = random.Random(seed)
    means = []
    n = len(diffs)
    for _ in range(rounds):
        means.append(sum(rng.choice(diffs) for _ in range(n)) / n)
    means.sort()
    lo = means[int(0.025 * rounds)]
    hi = means[int(0.975 * rounds) - 1]
    return [round(lo, 4), round(hi, 4)]


def summarize(rows: list[dict], baseline: str) -> dict:
    arms = sorted({r["arm"] for r in rows})
    per_arm: dict[str, dict] = {}
    for arm in arms:
        subset = [r for r in rows if r["arm"] == arm]
        scored = [r for r in subset if not r["empty"]]
        per_arm[arm] = {
            "runs": len(subset),
            "empty": len(subset) - len(scored),
            "scored": len(scored),
            "score_mean": _mean([r["score"] for r in scored]),
            "score_min": round(min((r["score"] for r in scored), default=0.0), 4),
            "score_max": round(max((r["score"] for r in scored), default=0.0), 4),
            "dimensions": {
                d: _mean([r["dimensions"][d] for r in scored]) for d in DIMENSIONS
            },
            "numbers_per_1k": _mean([r["numbers_per_1k"] for r in scored]),
            "chars_mean": round(_mean([r["chars"] for r in scored]), 1),
        }

    # 配对：同任务同 run 内比较（重复取均值），与聚合脚本的口径一致；
    # 空方案不参与密度配对（它是"未产出"，由只数单独体现）
    by_task: dict[tuple[str, str], dict[str, list[float]]] = {}
    for r in rows:
        if r["empty"]:
            continue
        key = (r["run_id"], r["task_id"])
        by_task.setdefault(key, {}).setdefault(r["arm"], []).append(r["score"])
    paired: dict[str, dict] = {}
    if baseline in arms:
        for arm in arms:
            if arm == baseline:
                continue
            diffs, win, lose = [], 0, 0
            for _, arms_vals in by_task.items():
                if arm not in arms_vals or baseline not in arms_vals:
                    continue
                a = sum(arms_vals[arm]) / len(arms_vals[arm])
                b = sum(arms_vals[baseline]) / len(arms_vals[baseline])
                diffs.append(a - b)
                if a > b + 1e-9:
                    win += 1
                elif a < b - 1e-9:
                    lose += 1
            paired[f"{arm} - {baseline}"] = {
                "tasks": len(diffs),
                "mean_diff": _mean(diffs),
                "ci95": bootstrap_ci(diffs),
                "win": win,
                "lose": lose,
                "tie": len(diffs) - win - lose,
            }
    return {"arms": per_arm, "paired": paired}


def render(summary: dict) -> str:
    lines = [
        "| 臂 | 记录数 | 空方案 | 机制具体度均值 | 区间 | 一致性 | 幂等 | 失败处理 | 可观测 | 参数密度/千字 | 平均字数 |",
        "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, row in summary["arms"].items():
        d = row["dimensions"]
        lines.append(
            f"| {arm} | {row['runs']} | {row['empty']} | {row['score_mean']:.3f} | "
            f"{row['score_min']:.2f}–{row['score_max']:.2f} | {d['data_consistency']:.2f} | "
            f"{d['idempotency']:.2f} | {d['failure_handling']:.2f} | {d['observability']:.2f} | "
            f"{row['numbers_per_1k']:.2f} | {row['chars_mean']:.0f} |"
        )
    if summary["paired"]:
        lines += [
            "",
            "| 配对（同任务） | 任务数 | 均值差 | Bootstrap 95% CI | 胜/负/平 |",
            "|---|---:|---:|---|---|",
        ]
        for name, row in summary["paired"].items():
            ci = row["ci95"]
            lines.append(
                f"| {name} | {row['tasks']} | {row['mean_diff']:+.3f} | "
                f"[{ci[0]:+.3f}, {ci[1]:+.3f}] | {row['win']}/{row['lose']}/{row['tie']} |"
            )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="方案机制具体度离线评分（规则固定，不调模型）")
    parser.add_argument("--root", required=True, help="实验原始记录目录（可含分片子目录）")
    parser.add_argument("--out", default="", help="结果 JSON 输出路径")
    parser.add_argument("--baseline", default="baseline_rubric", help="配对比较的参照臂")
    args = parser.parse_args()

    root = Path(args.root)
    rows = load_records(root)
    if not rows:
        print(f"未找到可评分记录: {root}")
        return 2
    summary = summarize(rows, args.baseline)
    print(render(summary))
    out = Path(args.out) if args.out else root / "mechanism-score.json"
    payload = {"root": str(root), "baseline": args.baseline, **summary, "records": rows}
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nsaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
