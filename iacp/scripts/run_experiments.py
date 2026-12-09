"""运行 7.8 / 7.9 对照实验（真实模型模式）。

用法（在 iacp/backend 环境、依赖服务可用时）：
    cd iacp/backend
    ../backend/venv/Scripts/python.exe ../scripts/run_experiments.py --kind all --out ../experiments/results

- 规划对照（7.8）：基线单节点规划 vs 扩展（PRO_AUTOGEN_ENABLED=true 且
  安装 autogen-agentchat 时走真实 AutoGen，否则内置讨论，backend 标签如实记录）；
  加 --direct-autogen 时再多一臂：直接调 AutoGen（单 Agent、无审查回路），
  用来区分"框架本身"和"IACP 编排"的贡献；
- 文档对照（7.9）：基线单次生成 vs 扩展（PRO_CREWAI_ENABLED=true 且安装
  crewai 时走真实 CrewAI，否则内置四阶段流水线）；
- --caller env 时直接读 LLM_MODEL/LLM_API_KEY/LLM_BASE_URL，不依赖数据库；
- 原始任务、模型输出、指标与失败样例逐条写入 --out 目录，summary.json 汇总。
"""
from __future__ import annotations

import argparse
import asyncio
import json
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
    parser.add_argument(
        "--caller",
        choices=["db", "env"],
        default="db",
        help="db=从 Agents 表取加密配置；env=读 LLM_MODEL/LLM_API_KEY/LLM_BASE_URL",
    )
    parser.add_argument(
        "--direct-autogen",
        action="store_true",
        help="增加“直接调 AutoGen”对照臂（单 Agent、无审查回路）",
    )
    parser.add_argument(
        "--with-repair",
        action="store_true",
        help="增加 extension_repair 臂：审查拒绝后回灌意见修订一次（自愈消融）",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="每个任务重复运行次数（统计均值/方差用；默认 1）",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=0,
        help="分片序号（0-based），配合 --shard-count 并行跑大数据集",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=1,
        help="分片总数；>1 时按步长切分 planning_tasks",
    )
    parser.add_argument(
        "--arms",
        default="",
        help="逗号分隔的规划对照臂，如 baseline,baseline_rubric,extension",
    )
    parser.add_argument(
        "--agent-id",
        default="",
        help="固定使用某个已注册 Agent 的模型配置（实验可复现，避免按注册顺序漂移）",
    )
    args = parser.parse_args()

    import inspect

    from app.pro.experiments import run_document_experiment, run_planning_experiment
    from app.pro.graph import _pro_extension_model_config, _pro_model_caller

    model_config = None
    pinned_model = ""
    if args.agent_id:
        from app.core.llm_client import resolve_agent_config_by_id
        from app.db import async_session
        from app.pro.llm_adapter import pro_chat_completion

        async with async_session() as db:
            cfg = await resolve_agent_config_by_id(db, args.agent_id)
        if cfg is None:
            print(f"指定 Agent 无可用模型配置: {args.agent_id}", file=sys.stderr)
            return 2
        pinned_model = cfg.model

        async def call_model(messages: list[dict]) -> str:
            result = await pro_chat_completion(cfg, messages, temperature=0.2)
            return result.text

    elif args.caller == "env":
        from app.core.llm_client import resolve_env_model_config
        from app.pro.llm_adapter import pro_chat_completion

        model_config = resolve_env_model_config()
        if model_config is None:
            print(
                "环境变量未提供模型：需要 LLM_MODEL / LLM_API_KEY，"
                "必要时补 LLM_BASE_URL 与 LLM_PROVIDER",
                file=sys.stderr,
            )
            return 2
        pinned_model = model_config.model

        async def call_model(messages: list[dict]) -> str:
            result = await pro_chat_completion(model_config, messages, temperature=0.2)
            return result.text

    else:
        call_model = _pro_model_caller()

    if args.direct_autogen and model_config is None:
        candidate = _pro_extension_model_config()
        if inspect.isawaitable(candidate):
            candidate = await candidate
        model_config = candidate
        if model_config is None:
            print(
                "无法解析 AutoGen 模型配置（需要已注册 Agent 或 --caller env），"
                "direct 臂将跳过",
                file=sys.stderr,
            )

    out = Path(args.out)
    shard_count = max(1, args.shard_count)
    shard_index = max(0, min(args.shard_index, shard_count - 1))
    arms = [a.strip() for a in args.arms.split(",") if a.strip()] or None
    tasks = None
    dataset_version = ""
    if shard_count > 1 or arms or args.repeat > 1:
        from app.pro.experiments import load_datasets

        ds = load_datasets()
        dataset_version = ds["dataset_version"]
        tasks = ds["planning_tasks"][shard_index::shard_count]

    if args.kind in ("planning", "all"):
        for rep in range(max(1, args.repeat)):
            if args.repeat == 1 and shard_count == 1:
                record_dir = out / "planning"
            else:
                record_dir = (
                    out / "planning" / f"rep-{rep + 1}" / f"shard-{shard_index + 1}"
                )
            record_dir.mkdir(parents=True, exist_ok=True)
            meta = {
                "agent_id": args.agent_id,
                "model": pinned_model or "db-first-agent",
                "caller": args.caller,
                "repeat": args.repeat,
                "repetition": rep + 1,
                "shard_index": shard_index,
                "shard_count": shard_count,
                "arms": arms or ["baseline", "extension"],
                "dataset_version": dataset_version,
            }
            (record_dir / "run-meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            summary = await run_planning_experiment(
                call_model,
                record_dir,
                tasks=tasks,
                max_rounds=args.max_rounds,
                model_config=model_config,
                with_repair=args.with_repair,
                arms=arms,
            )
            direct = summary["arms"].get("direct")
            repair = summary["arms"].get("extension_repair")
            rubric = summary["arms"].get("baseline_rubric")
            print(
                f"[planning rep={rep + 1} shard={shard_index + 1}/{shard_count}] "
                f"pass_rate baseline={summary['arms']['baseline']['pass_rate']} "
                f"rubric={rubric['pass_rate'] if rubric else 'n/a'} "
                f"direct={direct['pass_rate'] if direct else 'n/a'} "
                f"extension={summary['arms']['extension']['pass_rate']} "
                f"repair={repair['pass_rate'] if repair else 'n/a'} "
                f"first_pass={summary['arms']['extension'].get('first_pass_rate')}"
            )
    if args.kind in ("document", "all") and (args.kind == "document" or shard_index == 0):
        summary = await run_document_experiment(
            call_model, out / "document", model_config=model_config
        )
        print(f"[document] structure_pass_rate baseline={summary['arms']['baseline']['pass_rate']} "
              f"extension={summary['arms']['extension']['pass_rate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
