"""运行 7.8 / 7.9 对照实验（真实模型模式）。

用法（在 iacp/backend 环境、依赖服务可用时）：
    cd iacp/backend
    ../backend/venv/Scripts/python.exe ../scripts/run_experiments.py --kind all --out ../experiments/results

- 规划对照（7.8）：基线单节点规划 vs 扩展（PRO_AUTOGEN_ENABLED=true 且
  安装 autogen-agentchat 时走真实 AutoGen，否则内置讨论，backend 标签如实记录）；
- 文档对照（7.9）：基线单次生成 vs 扩展（PRO_CREWAI_ENABLED=true 且安装
  crewai 时走真实 CrewAI，否则内置四阶段流水线）；
- 原始任务、模型输出、指标与失败样例逐条写入 --out 目录，summary.json 汇总。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))


async def main() -> int:
    parser = argparse.ArgumentParser(description="IACP 对照实验运行器（7.8/7.9）")
    parser.add_argument("--kind", choices=["planning", "document", "all"], default="all")
    parser.add_argument(
        "--out",
        default=str(BACKEND_DIR.parent / "experiments" / "results"),
        help="原始记录输出目录",
    )
    parser.add_argument("--max-rounds", type=int, default=None, help="规划讨论最大轮次（1-5）")
    args = parser.parse_args()

    from app.pro.experiments import run_document_experiment, run_planning_experiment
    from app.pro.graph import _pro_model_caller

    call_model = _pro_model_caller()
    out = Path(args.out)

    if args.kind in ("planning", "all"):
        summary = await run_planning_experiment(
            call_model, out / "planning", max_rounds=args.max_rounds
        )
        print(f"[planning] pass_rate baseline={summary['arms']['baseline']['pass_rate']} "
              f"extension={summary['arms']['extension']['pass_rate']} "
              f"first_pass={summary['arms']['extension'].get('first_pass_rate')}")
    if args.kind in ("document", "all"):
        summary = await run_document_experiment(call_model, out / "document")
        print(f"[document] structure_pass_rate baseline={summary['arms']['baseline']['pass_rate']} "
              f"extension={summary['arms']['extension']['pass_rate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
