"""把组队基准里的"成功率"从仿真设定值换成线上实测值。

组队基准的 `expected_quality = 匹配度 × 成功率`，成功率默认由场景生成器
随机给定 0.55~0.96（脚本自己也标注"不代表真实代码生成质量"）。本脚本对着
真实执行数据统计"按 agent 类型的子任务成功率"，产出 `--rates-from` 能直接吃的
JSON，让那一半指标有出处。

口径：
- 数据源：`subtasks` × `agents`，按 `agents.type` 归组；
- 成功 = `subtasks.status == "success"`，失败 = `failed`；
  `pending/running/cancelled` 不计入分母（取消不是能力问题，进行中没有结论）；
- 区间用 Wilson，避免小样本下"1/1 = 100%"这种假精确；
- 匹配度那半截仍是规则定义，脚本不改它，也不替它背书。

用法（需要 PostgreSQL，与后端同一套 DATABASE_URL）：
    cd iacp/backend && python ../scripts/measure_agent_success_rates.py \
        --out ../experiments/results/team-allocation/agent-success-rates.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

# 与 team_allocation_benchmark.AGENT_TYPES 对齐
AGENT_TYPES = ("code", "test", "review", "doc", "plan")


def _wilson(success: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 1.0)
    p = success / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, centre - spread), min(1.0, centre + spread))


async def collect(min_samples: int) -> dict:
    from sqlalchemy import func, select

    from app.db import async_session
    from app.models.agent import Agent
    from app.models.task import SubTask

    async with async_session() as db:
        rows = await db.execute(
            select(Agent.type, SubTask.status, func.count(SubTask.id))
            .join(Agent, SubTask.agent_id == Agent.id)
            .where(SubTask.status.in_(("success", "failed")))
            .group_by(Agent.type, SubTask.status)
        )
        counts: dict[tuple[str, str], int] = {}
        for agent_type, status, count in rows.all():
            counts[(str(agent_type or ""), str(status))] = int(count)

    by_type: dict[str, dict] = {}
    seen: set[str] = set()
    for (agent_type, _status) in counts:
        if agent_type in seen:
            continue
        seen.add(agent_type)
        success = counts.get((agent_type, "success"), 0)
        failed = counts.get((agent_type, "failed"), 0)
        total = success + failed
        rate = round(success / total, 4) if total else 0.0
        base = agent_type.replace("_agent", "")
        entry = {
            "success": success,
            "failed": failed,
            "samples": total,
            "rate": rate,
            "wilson95": [round(v, 4) for v in _wilson(success, total)],
            "insufficient_samples": total < min_samples,
        }
        by_type[agent_type] = entry
        if base in AGENT_TYPES:
            by_type.setdefault(base, entry)
    return by_type


def main() -> int:
    parser = argparse.ArgumentParser(description="按 agent 类型统计线上子任务成功率")
    parser.add_argument(
        "--out",
        default=str(
            BACKEND_DIR.parent
            / "experiments"
            / "results"
            / "team-allocation"
            / "agent-success-rates.json"
        ),
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=20,
        help="低于该样本量时标 insufficient_samples（仍写入，但在结果里提示）",
    )
    args = parser.parse_args()

    try:
        by_type = asyncio.run(collect(args.min_samples))
    except Exception as exc:  # noqa: BLE001 - 需要 DB，缺库时给明确指引
        print(
            f"读取执行数据失败（需要 PostgreSQL，见 DATABASE_URL）: {exc}",
            file=sys.stderr,
        )
        return 2

    usable = {
        t: e["rate"]
        for t, e in by_type.items()
        if t in AGENT_TYPES and not e.get("insufficient_samples")
    }
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "subtasks × agents（status in success/failed，按 agents.type 归组）",
        "min_samples": args.min_samples,
        "by_type": {t: e["rate"] for t, e in by_type.items() if t in AGENT_TYPES},
        "detail": by_type,
        "sample": sum(e["samples"] for t, e in by_type.items() if t in AGENT_TYPES),
        "usable_types": sorted(usable),
        "note": (
            "只替换组队基准里的「成功率」；匹配度仍是规则定义。"
            "样本不足的类型不要直接当实测值用（标了 insufficient_samples）。"
        ),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for agent_type in AGENT_TYPES:
        entry = by_type.get(agent_type)
        if entry:
            print(
                f"[{agent_type}] {entry['success']}/{entry['samples']} = {entry['rate']} "
                f"wilson95={entry['wilson95']}"
            )
    print(f"写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
