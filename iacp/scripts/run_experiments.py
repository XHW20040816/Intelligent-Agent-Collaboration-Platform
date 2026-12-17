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
import random
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))


def _make_strict(cfg):
    """把单个模型配置包成"固定模型 + 429 退避重试"的调用函数。

    实验的可归因性依赖"同一臂内模型恒定"：框架自带的候选回落（
    `llm_client` 在 429/超时时切到下一个候选 Agent）会把某几次调用悄悄换成
    另一个模型，记录里还看不出来。这里只重试不切换，失败就抛错记 failed。
    """
    from app.pro.llm_adapter import pro_chat_completion

    async def call(messages: list[dict]) -> str:
        delay = 20.0
        last: Exception | None = None
        for _ in range(6):
            try:
                result = await pro_chat_completion(cfg, messages, temperature=0.2)
                return result.text
            except Exception as exc:  # noqa: BLE001 - 只对限流退避，其余原样抛出
                msg = str(exc).lower()
                if not any(k in msg for k in ("429", "rate limit", "concurrency", "too many")):
                    raise
                last = exc
                await asyncio.sleep(delay + random.uniform(0, 5))
                delay = min(delay * 2, 120)
        raise last if last else RuntimeError("strict caller exhausted")

    call.model_name = cfg.model
    return call


def _clone_cfg(cfg, model_name: str):
    """借同提供方的凭据/端点换一个模型名（DashScope 同 key 下 max/plus/flash 通用）。"""
    import copy

    new = copy.copy(cfg)
    new.model = model_name
    return new


async def _resolve_model_cfg(model_name: str, caller: str, clone_from: str = ""):
    """按模型名取已注册配置（`--strict-model` 用），无则 None。

    `clone_from`：同提供方已有配置的模型名；未注册的模型名借用它的 base_url/密钥。
    """
    from app.core.llm_client import _registered_agent_configs
    from app.db import async_session

    if caller == "env":
        from app.core.llm_client import resolve_env_model_config

        cfg = resolve_env_model_config()
        if cfg is None:
            return None
        return cfg if cfg.model == model_name else None
    async with async_session() as db:
        cfgs = await _registered_agent_configs(db)
    for cfg in cfgs:
        if cfg.model == model_name:
            return cfg
    if clone_from:
        for cfg in cfgs:
            if cfg.model == clone_from:
                return _clone_cfg(cfg, model_name)
    return None


async def _build_role_models(caller: str, clone_from: str = "") -> dict:
    """按"角色 → 模型"的既有依据组装各角色的调用函数（模型混合消融用）。

    依据来自 `experiments/intent-eval/agent-model-assignment.json`（4 模型 × 30 题 ×
    2 次的意图解析评测结果），不是手工指定。任一模型无法解析（未注册/无密钥）
    就整体放弃，避免跑出一条"名义混合、实际单模型"的假臂。
    """
    from app.core.llm_client import _registered_agent_configs
    from app.db import async_session
    from harness.planning import load_model_assignment

    assignment = load_model_assignment()
    if not assignment:
        return {}

    by_model: dict = {}
    if caller == "env":
        from app.core.llm_client import resolve_env_model_config

        cfg = resolve_env_model_config()
        if cfg is not None:
            by_model[cfg.model] = cfg
    else:
        async with async_session() as db:
            for cfg in await _registered_agent_configs(db):
                by_model.setdefault(cfg.model, cfg)

    missing = [m for m in sorted(set(assignment.values())) if m not in by_model]
    if missing and clone_from:
        donor = by_model.get(clone_from)
        if donor is not None:
            for model in missing:
                by_model[model] = _clone_cfg(donor, model)
            missing = []
    if missing:
        print(f"[model-mix] 缺少模型配置: {missing}", file=sys.stderr)
        return {}

    def make(cfg):
        return _make_strict(cfg)

    return {role: make(by_model[model]) for role, model in assignment.items()}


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
        help="逗号分隔的规划对照臂，如 baseline,baseline_rubric,baseline_rubric_skill,extension",
    )
    parser.add_argument(
        "--with-skills",
        action="store_true",
        help="增加 baseline_rubric_skill 臂（技能注入消融；会自动带上 baseline_rubric 以便配对）",
    )
    parser.add_argument(
        "--model-mix",
        action="store_true",
        help=(
            "增加模型混合臂：规划者/审查者用不同模型（角色→模型取自 "
            "experiments/intent-eval/agent-model-assignment.json；需对应模型均已注册）"
        ),
    )
    parser.add_argument(
        "--agent-id",
        default="",
        help="固定使用某个已注册 Agent 的模型配置（实验可复现，避免按注册顺序漂移）",
    )
    parser.add_argument(
        "--strict-model",
        default="",
        help=(
            "固定单模型并只重试不回落（如 deepseek-v4-pro）。429 时指数退避重试，"
            "绝不切换到候选 Agent，保证同一臂内模型恒定；并行分片时必加"
        ),
    )
    parser.add_argument(
        "--clone-from",
        default="",
        help=(
            "借用某个已注册模型的端点与密钥来跑同提供方的其它模型名"
            "（如 DashScope 的 qwen-plus/qwen-max 共用 qwen-flash 的 key）"
        ),
    )
    parser.add_argument(
        "--judge-model",
        default="",
        help=(
            "判定器单独用一个模型（如换 flash 基座时判定仍用 deepseek-v4-pro）。"
            "换基座不换裁判，跨轮次的通过率才可比"
        ),
    )
    args = parser.parse_args()

    import inspect

    from harness.planning import run_document_experiment, run_planning_experiment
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
                "环境变量未提供模型：需要 LLM_MODEL / LLM_API_KEY，" "必要时补 LLM_BASE_URL 与 LLM_PROVIDER",
                file=sys.stderr,
            )
            return 2
        pinned_model = model_config.model

        async def call_model(messages: list[dict]) -> str:
            result = await pro_chat_completion(model_config, messages, temperature=0.2)
            return result.text

    else:
        call_model = _pro_model_caller()

    if args.strict_model:
        strict_cfg = await _resolve_model_cfg(
            args.strict_model, args.caller, args.clone_from
        )
        if strict_cfg is None:
            print(f"找不到模型配置: {args.strict_model}", file=sys.stderr)
            return 2
        call_model = _make_strict(strict_cfg)
        pinned_model = strict_cfg.model

    if args.direct_autogen and model_config is None:
        candidate = _pro_extension_model_config()
        if inspect.isawaitable(candidate):
            candidate = await candidate
        model_config = candidate
        if model_config is None:
            print(
                "无法解析 AutoGen 模型配置（需要已注册 Agent 或 --caller env），" "direct 臂将跳过",
                file=sys.stderr,
            )

    role_models = None
    if args.model_mix:
        role_models = await _build_role_models(args.caller, args.clone_from)
        if not role_models:
            print(
                "无法组装模型混合臂：agent-model-assignment.json 里的模型需要都能从"
                " Agents 表解析（或 --caller env 提供），本次不追加混合臂",
                file=sys.stderr,
            )

    judge_call = None
    if args.judge_model:
        judge_cfg = await _resolve_model_cfg(args.judge_model, args.caller, args.clone_from)
        if judge_cfg is None:
            print(f"找不到判定模型配置: {args.judge_model}", file=sys.stderr)
            return 2
        judge_call = _make_strict(judge_cfg)
        print(f"[judge] 判定器固定为 {judge_cfg.model}")

    out = Path(args.out)
    shard_count = max(1, args.shard_count)
    shard_index = max(0, min(args.shard_index, shard_count - 1))
    arms = [a.strip() for a in args.arms.split(",") if a.strip()] or None
    if args.with_skills:
        arms = arms or ["baseline", "baseline_rubric", "extension"]
        # 配对消融需要两臂都在：只加技能臂而不加对照臂，summary 里出不了差值
        for required in ("baseline_rubric", "baseline_rubric_skill"):
            if required not in arms:
                arms.append(required)
    tasks = None
    dataset_version = ""
    if shard_count > 1 or arms or args.repeat > 1:
        from harness.planning import load_datasets

        ds = load_datasets()
        dataset_version = ds["dataset_version"]
        tasks = ds["planning_tasks"][shard_index::shard_count]

    if args.kind in ("planning", "all"):
        for rep in range(max(1, args.repeat)):
            if args.repeat == 1 and shard_count == 1:
                record_dir = out / "planning"
            else:
                record_dir = out / "planning" / f"rep-{rep + 1}" / f"shard-{shard_index + 1}"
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
            (record_dir / "run-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            summary = await run_planning_experiment(
                call_model,
                record_dir,
                tasks=tasks,
                max_rounds=args.max_rounds,
                model_config=model_config,
                with_repair=args.with_repair,
                arms=arms,
                role_models=role_models,
                judge_call=judge_call,
            )
            direct = summary["arms"].get("direct")
            repair = summary["arms"].get("extension_repair")
            rubric = summary["arms"].get("baseline_rubric")
            skill = summary["arms"].get("baseline_rubric_skill")
            skill_only = summary["arms"].get("baseline_skill_only")
            extension = summary["arms"].get("extension")
            ext_skill = summary["arms"].get("extension_skill")
            mixed_skill = summary["arms"].get("extension_mixed_skill")
            ablation = summary.get("skill_ablation") or {}
            bare = (summary["arms"].get("baseline") or {}).get("pass_rate", "n/a")
            print(
                f"[planning rep={rep + 1} shard={shard_index + 1}/{shard_count}] "
                f"pass_rate baseline={bare} "
                f"rubric={rubric['pass_rate'] if rubric else 'n/a'} "
                f"skill={skill['pass_rate'] if skill else 'n/a'} "
                f"skill_only={skill_only['pass_rate'] if skill_only else 'n/a'} "
                f"skill_delta={ablation.get('delta_pass_rate', 'n/a')} "
                f"skill_p={ablation.get('mcnemar_p', 'n/a')} "
                f"direct={direct['pass_rate'] if direct else 'n/a'} "
                f"extension={extension['pass_rate'] if extension else 'n/a'} "
                f"ext_skill={ext_skill['pass_rate'] if ext_skill else 'n/a'} "
                f"mixed_skill={mixed_skill['pass_rate'] if mixed_skill else 'n/a'} "
                f"repair={repair['pass_rate'] if repair else 'n/a'} "
                f"first_pass={extension.get('first_pass_rate') if extension else 'n/a'}"
            )
    if args.kind in ("document", "all") and (args.kind == "document" or shard_index == 0):
        summary = await run_document_experiment(call_model, out / "document", model_config=model_config)
        print(
            f"[document] structure_pass_rate baseline={summary['arms']['baseline']['pass_rate']} "
            f"extension={summary['arms']['extension']['pass_rate']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
