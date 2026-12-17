# -*- coding: utf-8 -*-
"""自愈机制的配对故障注入基准。

不是真实模型任务，而是机制级对照：每次试验给主 Agent、两个备用 Agent 和
LLM 兜底各预生成一个“是否失败”的随机数；基线只调用主 Agent，自愈走
主 Agent → 2 个同类型备用 → LLM 兜底。两臂共享同一组失败抽样，因此可以做
配对 McNemar 检验。

运行（需要测试 Redis，默认 127.0.0.1:6380/15）：
    python iacp/scripts/self_healing_benchmark.py
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6380/15")

# sys.path / 环境变量必须先就位，再导入 app.*（否则脱离 backend 目录直接跑会失败）
from app.core.experiment_stats import mcnemar_exact, wilson_interval  # noqa: E402
from app.core.self_healing import self_healing_execute  # noqa: E402


async def run() -> dict:
    import app.services.agent_service as agent_service

    current_agents: list[dict] = []

    async def fake_list_online(_db):
        return current_agents

    # self_healing_execute 内部惰性导入该函数，替换模块属性即可注入假 Agent
    agent_service.list_online_agents = fake_list_online

    from app.core.redis_client import get_redis

    redis = await get_redis()
    await redis.flushdb()

    rng = random.Random(20261207)
    total = 200
    failure_rate = 0.5
    baseline_success = 0
    healing_success = 0
    b = c = 0
    trials = []

    for index in range(total):
        prefix = f"bench{index}"
        agents = [
            {"id": f"{prefix}-a0", "name": "primary", "type": "code_generation", "status": "online"},
            {"id": f"{prefix}-a1", "name": "alt-1", "type": "code_generation", "status": "online"},
            {"id": f"{prefix}-a2", "name": "alt-2", "type": "code_generation", "status": "online"},
        ]
        current_agents[:] = agents
        # 4 个独立抽样：主、备1、备2、LLM 兜底
        failed = [rng.random() < failure_rate for _ in range(4)]

        async def execute(
            agent_id: str, _agent_type: str, _attempt: str, bound_failed: list = failed
        ) -> dict:
            slot = int(agent_id.rsplit("-a", 1)[1])
            if bound_failed[slot]:
                raise TimeoutError(f"injected timeout: {agent_id}")
            return {"ok": True, "agent_id": agent_id}

        async def llm_fallback(
            _agent_type: str, _attempt: int, bound_failed: list = failed
        ) -> dict:
            if bound_failed[3]:
                raise RuntimeError("injected llm fallback failure")
            return {"ok": True, "fallback": True}

        base_ok = not failed[0]
        healing_ok = True
        try:
            await self_healing_execute(
                agents[0]["id"],
                "code_generation",
                None,
                execute,
                llm_fallback,
                query_text="",
                task_id="",
            )
        except Exception:
            healing_ok = False

        baseline_success += int(base_ok)
        healing_success += int(healing_ok)
        if not base_ok and healing_ok:
            b += 1
        if base_ok and not healing_ok:
            c += 1
        trials.append(
            {
                "trial": index + 1,
                "primary_failed": failed[0],
                "baseline_success": base_ok,
                "healing_success": healing_ok,
            }
        )

    await redis.flushdb()

    p_value = mcnemar_exact(b, c)
    base_ci = wilson_interval(baseline_success, total)
    heal_ci = wilson_interval(healing_success, total)
    result = {
        "benchmark": "self-healing-paired-failure-injection",
        "note": (
            "机制级故障注入基准，不是真实模型任务；用于验证断路器/故障转移/"
            "LLM 兜底在瞬时故障下的恢复能力。两臂共享失败抽样，McNemar 配对检验。"
        ),
        "seed": 20261207,
        "trials": total,
        "failure_rate_per_attempt": failure_rate,
        "attempts": 4,
        "baseline": {
            "success": baseline_success,
            "total": total,
            "rate": round(baseline_success / total, 4),
            "ci95": [round(base_ci[0], 4), round(base_ci[1], 4)],
        },
        "self_healing": {
            "success": healing_success,
            "total": total,
            "rate": round(healing_success / total, 4),
            "ci95": [round(heal_ci[0], 4), round(heal_ci[1], 4)],
        },
        "mcnemar": {
            "baseline_fail_healing_pass": b,
            "baseline_pass_healing_fail": c,
            "p_value": p_value,
        },
        "trials_detail": trials,
    }

    out_dir = ROOT / "experiments" / "results" / "self-healing"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "self-healing-benchmark.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    result = asyncio.run(run())
    print(json.dumps({k: v for k, v in result.items() if k != "trials_detail"}, ensure_ascii=False, indent=2))
