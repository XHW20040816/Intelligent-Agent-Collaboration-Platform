"""意图解析评测：标注集 × 分维度判定，输出准确率与 95% 置信区间。

不把结果压成一个"准确率"：意图解析输出是结构化五元组，类型对不对、子任务
拆得对不对、结构能不能落库、方案能不能过执行审计，是四个独立问题。

模式：

- ``--fixtures``：回放已记录的解析输出（离线，CI/无模型环境可跑）；
- ``--live``：真实调用 ``parse_intent``（需 DATABASE_URL 与已注册模型），
  每条重复 ``--repeats`` 次；
- ``--live --models A,B,C``：多模型横向对比。每个模型独立调用并清空兜底候选，
  保证结果可归因到被测模型。指标只对当次模型/提示词/标注集成立，换模型或改
  提示词必须重跑；语义正确性仍需人工抽检。

判定维度：

- ``intent_type``：intent_type 是否与标注一致；
- ``subtasks``：是否包含必备角色（must_include）且数量落在标注区间内；
- ``structure``：五元组结构完整（目标/需求/描述/优先级/验收/依赖/文件）；
- ``executable``：子任务合并进 project_spec 后能否通过 ``audit_project_plan``；
- ``stability``：同一输入多次运行之间 agent_type 集合的 Jaccard 均值。

用法（在 iacp/backend 下）::

    python ../scripts/intent_benchmark.py --fixtures ../experiments/intent-eval/fixtures.json
    python ../scripts/intent_benchmark.py --live --repeats 3 --json-out ../experiments/intent-eval/live.json
    python ../scripts/intent_benchmark.py --live --repeats 2 \
        --models "flash=deepseek-flash,pro=deepseek-v4-pro,qwen=qwen-flash-2025-07-28" \
        --json-out ../experiments/intent-eval/live-multi-model.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DEFAULT_CASES = Path(__file__).resolve().parents[1] / "experiments" / "intent-eval" / "cases.jsonl"
DIMS = ("intent_type", "subtasks", "structure", "executable")
SEED = 20261211


def load_cases(path: Path) -> list[dict]:
    """读取 JSONL 标注集；字段缺失直接报错，避免"标注写错→指标虚高"。"""
    cases = []
    for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{index} JSON 解析失败: {exc}") from exc
        for key in ("id", "user_input", "expect"):
            if key not in case:
                raise ValueError(f"{path}:{index} 缺少字段 {key}")
        expect = case["expect"]
        for key in ("intent_type", "must_include", "min_subtasks"):
            if key not in expect:
                raise ValueError(f"{path}:{index} 缺少 expect.{key}")
        cases.append(case)
    if not cases:
        raise ValueError(f"{path} 里没有用例")
    return cases


def load_fixtures(path: Path) -> dict[str, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("fixtures 必须是 {case_id: [parsed, ...]} 的 JSON 对象")
    return data


def _agent_types(parsed: dict) -> list[str]:
    return sorted(
        str(st.get("agent_type") or "") for st in (parsed.get("subtasks") or [])
    )


def _structure_errors(parsed: dict, expect: dict) -> list[str]:
    """结构完整性的确定性检查；返回错误码列表，空列表表示通过。"""
    errors: list[str] = []
    subtasks = parsed.get("subtasks") or []
    if not subtasks:
        errors.append("no_subtasks")
    if not str(parsed.get("target_description") or "").strip():
        errors.append("missing_target_description")
    if not (parsed.get("requirements") or []):
        errors.append("missing_requirements")

    node_ids = {str(st.get("node_id")) for st in subtasks}
    for st in subtasks:
        if not str(st.get("description") or "").strip():
            errors.append("missing_description")
        try:
            priority = int(st.get("priority"))
        except (TypeError, ValueError):
            priority = 0
        if not 1 <= priority <= 5:
            errors.append("bad_priority")
        if expect.get("requires_acceptance") and not (st.get("acceptance") or []):
            errors.append("missing_acceptance")
        for dep in st.get("dependencies") or []:
            if str(dep) not in node_ids:
                errors.append("dangling_dependency")
    if expect.get("requires_files") and not any(st.get("files") for st in subtasks):
        errors.append("missing_files")
    return errors


def _audit_spec(parsed: dict) -> dict:
    """把子任务合并进 project_spec，得到执行前审计用的视图。

    与 ``intent_parser._audit_spec`` 同口径：模型返回的 project_spec 只带
    file_tree/entry_points，子任务的 files/acceptance 需要从 subtasks 合并进去，
    直接拿原始 project_spec 去审计会永远是 missing_subtasks。
    """
    spec = dict(parsed.get("project_spec") or {})
    spec["subtasks"] = [
        {
            "id": str(st.get("node_id") or ""),
            "files": list(st.get("files") or []),
            "acceptance": list(st.get("acceptance") or []),
            "depends_on": list(st.get("dependencies") or []),
        }
        for st in parsed.get("subtasks") or []
        if isinstance(st, dict)
    ]
    return spec


def _audit_passed(parsed: dict) -> bool | None:
    """子任务视图能否通过执行前审计；完全没有项目级规划时返回 None。"""
    spec = _audit_spec(parsed)
    if not (
        spec.get("file_tree")
        or spec.get("entry_points")
        or any(task.get("files") for task in spec["subtasks"])
    ):
        return None
    from app.pro.plan_audit import audit_project_plan

    return bool(audit_project_plan(spec).get("passed"))


def score_run(case: dict, parsed: dict) -> dict:
    """对一次解析结果打分。

    子任务维度用"必备角色 + 数量区间"而不是精确数量：解析器的产品行为是把
    需求展开成可运行项目（代码/测试/审查/文档），用精确条数判定等于在惩罚
    既定设计。
    """
    expect = case["expect"]
    agents = set(_agent_types(parsed))
    needed = [agent for agent in expect.get("must_include") or [] if agent]
    count = len(parsed.get("subtasks") or [])
    subtasks_ok = (
        all(agent in agents for agent in needed)
        and count >= int(expect.get("min_subtasks", 0))
        and count <= int(expect.get("max_subtasks", 99))
    )
    structure_errors = _structure_errors(parsed, expect)
    return {
        "id": case["id"],
        "intent_type": str(parsed.get("intent_type") or "") == expect["intent_type"],
        "subtasks": subtasks_ok,
        "structure": not structure_errors,
        "executable": _audit_passed(parsed),
        "errors": structure_errors,
    }


def _jaccard(left: set, right: set) -> float:
    union = left | right
    return len(left & right) / len(union) if union else 1.0


def stability(runs: list[dict]) -> float:
    """多次运行之间 agent_type 集合的平均 Jaccard（1.0 表示完全稳定）。"""
    if len(runs) < 2:
        return 1.0
    scores = []
    for index in range(len(runs) - 1):
        scores.append(
            _jaccard(set(_agent_types(runs[index])), set(_agent_types(runs[index + 1])))
        )
    return sum(scores) / len(scores)


def _rate(flags: list[bool]) -> float:
    return sum(1 for flag in flags if flag) / len(flags) if flags else 0.0


def bootstrap_ci(flags: list[bool], iterations: int = 1000, seed: int = SEED) -> list[float]:
    """Bootstrap 95% 置信区间；样本极少时退化为 [rate, rate]。"""
    if not flags:
        return [0.0, 0.0]
    if len(flags) < 3:
        rate = _rate(flags)
        return [rate, rate]
    rng = random.Random(seed)
    rates = []
    n = len(flags)
    for _ in range(iterations):
        sample = [flags[rng.randrange(n)] for _ in range(n)]
        rates.append(_rate(sample))
    rates.sort()
    low = rates[int(0.025 * (len(rates) - 1))]
    high = rates[int(0.975 * (len(rates) - 1))]
    return [round(low, 4), round(high, 4)]


def summarize(scored: list[dict], stabilities: list[float]) -> dict:
    """按维度汇总（executable=None 的运行不计入分母）。"""
    dimensions: dict[str, dict] = {}
    for dim in DIMS:
        flags = [item[dim] for item in scored if item[dim] is not None]
        dimensions[dim] = {
            "rate": round(_rate(flags), 4),
            "ci95": bootstrap_ci(flags),
            "n": len(flags),
            "skipped": len(scored) - len(flags),
        }
    dimensions["stability"] = {
        "mean_jaccard": round(sum(stabilities) / len(stabilities), 4) if stabilities else 1.0,
        "n": len(stabilities),
    }
    return dimensions


async def run_live(
    cases: list[dict], repeats: int, owner_id: str, profile: str,
    model_config=None, context_cache: dict | None = None,
) -> dict:
    """真实调用意图解析（需要数据库与已注册模型）。

    ``model_config`` 非空时强制本次评测使用该模型（parse_intent 内部会清空
    兜底候选，保证结果可归因）；不传时沿用生产默认解析路径。

    ``context_cache`` 非空时把知识库上下文检索（Ontology 对齐等，本身会调用
    另一个 LLM 且每次结果有随机性）按输入缓存。它是与被测模型无关的预处理，
    缓存后所有模型/重复看到完全相同的上下文——既让跨模型对比更可控，也避免
    把几十秒的增强开销重复 240 次。传 None 时保持逐次检索的原行为。
    """
    import sys as _sys

    from app.core.intent_parser import parse_intent
    from app.db import async_session

    if context_cache is not None:
        intent_parser = _sys.modules["app.core.intent_parser"]
        original_context = intent_parser.get_context_for_intent

        async def cached_context(task_text, db, owner_id=None, scope=None):
            if task_text not in context_cache:
                context_cache[task_text] = await original_context(
                    task_text, db, owner_id=owner_id, scope=scope
                )
            return context_cache[task_text]

        intent_parser.get_context_for_intent = cached_context

    try:
        runs: dict[str, list[dict]] = {}
        async with async_session() as db:
            for case in cases:
                outputs = []
                for _ in range(repeats):
                    kwargs = {"owner_id": owner_id, "runtime_profile": profile}
                    if model_config is not None:
                        kwargs["model_config"] = model_config
                    try:
                        outputs.append(await parse_intent(case["user_input"], db, **kwargs))
                    except Exception:  # noqa: BLE001 - 解析失败按空结果计，不能中断整批评测
                        outputs.append({})
                runs[case["id"]] = outputs
        return runs
    finally:
        if context_cache is not None:
            intent_parser.get_context_for_intent = original_context


def evaluate(cases: list[dict], runs: dict[str, list[dict]]) -> tuple[list[dict], list[float], int]:
    """按用例打分；fixtures 没覆盖到的用例跳过（回放文件可以是子集）。"""
    scored: list[dict] = []
    stabilities: list[float] = []
    covered = 0
    for case in cases:
        outputs = runs.get(case["id"])
        if not outputs:
            continue
        covered += 1
        for parsed in outputs:
            scored.append(score_run(case, parsed or {}))
        stabilities.append(stability(outputs))
    return scored, stabilities, covered


def _print_summary(dimensions: dict, total_runs: int, mode: str) -> None:
    print(f"模式: {mode}  运行次数: {total_runs}")
    for dim in DIMS:
        item = dimensions[dim]
        ci = item["ci95"]
        skipped = f"  跳过 {item['skipped']} 次" if item["skipped"] else ""
        print(
            f"{dim:10s} {item['rate'] * 100:6.2f}%  "
            f"95%CI [{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%]  n={item['n']}{skipped}"
        )
    print(f"stability  {dimensions['stability']['mean_jaccard']:.4f} (平均 Jaccard)")


def per_case_stats(scored: list[dict]) -> dict:
    """按用例汇总"通过次数/有效次数"，便于定位是哪些用例在拖后腿。"""
    stats: dict[str, dict] = {}
    for item in scored:
        row = stats.setdefault(
            item["id"], {dim: {"passed": 0, "n": 0} for dim in DIMS}
        )
        for dim in DIMS:
            if item[dim] is None:
                continue
            row[dim]["n"] += 1
            if item[dim]:
                row[dim]["passed"] += 1
    return stats


async def resolve_model_specs(specs: list[str], owner_id: str) -> list[dict]:
    """把用户给出的模型标识解析成可直接调用的 ModelConfig 列表。

    spec 支持三种写法（可混用）：
      - agent 的 UUID（36 位）→ 按 id 精确取；
      - 模型名（如 deepseek-flash）→ 在所有已注册 Agent 里按 model 精确匹配；
      - ``别名=模型名或UUID`` → 自定义结果中的展示名。

    只使用数据库中已注册的模型配置（与生产同源），不读取任何明文密钥；
    ``owner_id`` 为空时取平台全局 Agent，非空时取"本人 + 全局"。
    """
    from sqlalchemy import select

    from app.db import async_session
    from app.models.agent import Agent

    async with async_session() as db:
        result = await db.execute(
            select(Agent).where(Agent.model != "", Agent.status.notin_(("paused", "pending")))
        )
        agents = {str(a.id): a for a in result.scalars().all()}

    resolved: list[dict] = []
    for raw in specs:
        spec = raw.strip()
        if not spec:
            continue
        alias, _, target = spec.partition("=")
        alias = alias.strip() or target
        target = (target or spec).strip()

        agent = agents.get(target)
        if agent is None:
            matches = [a for a in agents.values() if a.model == target]
            if not matches:
                raise ValueError(f"未找到模型或 Agent: {target}")
            matches.sort(key=lambda a: (a.status != "online", a.last_error or "", str(a.created_at)))
            agent = matches[0]

        config = await _resolve_config_for_agent(str(agent.id), owner_id)
        resolved.append({
            "alias": alias,
            "agent_id": str(agent.id),
            "agent_name": agent.name,
            "model": agent.model,
            "config": config,
        })
    return resolved


async def _resolve_config_for_agent(agent_id: str, owner_id: str):
    from app.core.llm_client import resolve_agent_config_by_id
    from app.db import async_session

    async with async_session() as db:
        config = await resolve_agent_config_by_id(db, agent_id, owner_id=owner_id or None)
    if config is None:
        raise ValueError(f"Agent {agent_id} 无可用模型配置（api_key 缺失或归属校验失败）")
    return config


def model_descriptor(item: dict) -> dict:
    """结果里只留可公开的模型元信息，绝不写入 api_key。"""
    config = item["config"]
    return {
        "alias": item["alias"],
        "agent_id": item["agent_id"],
        "agent_name": item["agent_name"],
        "model": item["model"],
        "provider": getattr(config, "provider", ""),
        "base_url": getattr(config, "base_url", ""),
        "api_format": str(getattr(config, "api_format", "")),
    }


def summarize_multi(cases: list[dict], per_model: dict[str, dict[str, list[dict]]]) -> dict:
    """给每个模型独立打分并生成横向对比；口径与单模型模式完全一致。"""
    models = []
    for alias, runs in per_model.items():
        scored, stabilities, covered = evaluate(cases, runs)
        if not scored:
            continue
        dimensions = summarize(scored, stabilities)
        models.append({
            "alias": alias,
            "runs": len(scored),
            "covered": covered,
            "dimensions": dimensions,
            "per_case": per_case_stats(scored),
            "failed_cases": sorted({item["id"] for item in scored if not item["structure"]}),
            "weak_cases": sorted({
                item["id"] for item in scored
                if item["intent_type"] is False or item["subtasks"] is False
            }),
        })

    comparison: dict[str, dict[str, float]] = {}
    for dim in DIMS:
        comparison[dim] = {
            item["alias"]: item["dimensions"][dim]["rate"] for item in models
        }
    comparison["stability"] = {
        item["alias"]: item["dimensions"]["stability"]["mean_jaccard"] for item in models
    }
    return {"models": models, "comparison": comparison}


def _print_multi_summary(summary: dict) -> None:
    comparison = summary["comparison"]
    models = [item["alias"] for item in summary["models"]]
    width = max([10, *(len(name) for name in models)])
    header = "维度".ljust(12) + "".join(name.ljust(width + 2) for name in models)
    print(header)
    dims = (*DIMS, "stability")
    for dim in dims:
        row = dim.ljust(12)
        for name in models:
            row += f"{comparison[dim][name] * 100:6.2f}%".ljust(width + 2)
        print(row)
    for item in summary["models"]:
        if item["failed_cases"]:
            print(f"[{item['alias']}] 结构未通过: " + ", ".join(item["failed_cases"]))


async def _multi_pipeline(
    args: argparse.Namespace, cases: list[dict], specs: list[str],
) -> tuple[list[dict], dict[str, dict[str, list[dict]]]]:
    """在单个事件循环里完成"解析模型 → 逐模型调用"，避免重复 asyncio.run
    关闭事件循环后，缓存的 DB 连接与 OpenAI 客户端失效（Event loop is closed）。
    """
    resolved = await resolve_model_specs(specs, args.owner_id)
    # 知识库上下文（Ontology 对齐会调用另一个 LLM，且结果有随机性）按输入缓存一次，
    # 让所有模型看到完全相同的上下文，避免把跨模型对比变成"上下文也随机"的噪声。
    context_cache: dict[str, str] = {}
    per_model: dict[str, dict[str, list[dict]]] = {}
    for item in resolved:
        print(f"→ 评测 {item['alias']} ({item['model']}) ...", flush=True)
        try:
            per_model[item["alias"]] = await run_live(
                cases, args.repeats, args.owner_id, args.profile, item["config"],
                context_cache=context_cache,
            )
        except Exception as exc:  # noqa: BLE001 - 单模型失败不影响其他模型
            print(f"  BLOCKED: {item['alias']} 评测失败（{exc}），该模型不计入对比")
            per_model[item["alias"]] = {}
    print(f"知识上下文缓存: {len(context_cache)} 条（跨 {len(resolved)} 模型共用）", flush=True)
    return resolved, per_model


def _run_multi(args: argparse.Namespace, cases: list[dict]) -> int:
    """多模型模式：逐模型真实调用，独立打分后生成横向对比。"""
    specs = [item for item in args.models.split(",") if item.strip()]
    try:
        resolved, per_model = asyncio.run(_multi_pipeline(args, cases, specs))
    except Exception as exc:  # noqa: BLE001 - 模型配置解析失败明确 BLOCKED
        print(f"BLOCKED: 无法解析模型列表（{exc}）")
        return 2
    if not resolved:
        print("BLOCKED: --models 未给出任何模型")
        return 2

    descriptors = [model_descriptor(item) for item in resolved]
    if not any(per_model.values()):
        print("BLOCKED: 所有模型均无可用结果")
        return 2

    summary = summarize_multi(cases, per_model)
    meta = {item["alias"]: item for item in descriptors}
    print(f"标注集覆盖: {len(cases)} 条用例 × 每模型 {args.repeats} 次重复")
    _print_multi_summary(summary)

    if args.json_out:
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "mode": f"live-multi(repeats={args.repeats}, profile={args.profile})",
            "cases": len(cases),
            "repeats": args.repeats,
            "models_meta": [meta[item["alias"]] for item in summary["models"]],
            "models": summary["models"],
            "comparison": summary["comparison"],
            "notes": [
                "指标只对本次实测的模型/提示词/标注集成立，换模型或改提示词必须重跑",
                "judgement 为规则化判定（类型/角色/结构/审计），语义正确性仍需人工抽检",
            ],
        }
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"结果已写入 {args.json_out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="意图解析标注集评测")
    parser.add_argument("--cases", default=str(DEFAULT_CASES), help="标注集 JSONL")
    parser.add_argument("--fixtures", default="", help="回放文件（无模型环境）")
    parser.add_argument("--live", action="store_true", help="真实调用意图解析")
    parser.add_argument("--repeats", type=int, default=1, help="每条用例重复次数")
    parser.add_argument("--owner-id", default="", help="live 模式下的 owner_id")
    parser.add_argument("--profile", default="flash", help="live 模式的运行时档位")
    parser.add_argument(
        "--models", default="",
        help="逗号分隔的模型列表（agent UUID / 模型名 / 别名=模型名），启用多模型对比",
    )
    parser.add_argument("--json-out", default="", help="结果 JSON 输出路径")
    args = parser.parse_args(argv)

    if not args.fixtures and not args.live:
        print("BLOCKED: 需要 --fixtures（回放）或 --live（真实调用）")
        return 2
    if args.repeats <= 0:
        print("BLOCKED: --repeats 必须为正整数")
        return 2
    if args.models and not args.live:
        print("BLOCKED: --models 多模型模式仅支持 --live")
        return 2
    if args.models and args.fixtures:
        print("BLOCKED: --models 与 --fixtures 不能同时使用")
        return 2

    cases = load_cases(Path(args.cases))
    if args.models:
        return _run_multi(args, cases)
    if args.fixtures:
        runs = load_fixtures(Path(args.fixtures))
        mode = "fixtures(回放)"
    else:
        try:
            runs = asyncio.run(run_live(cases, args.repeats, args.owner_id, args.profile))
        except Exception as exc:  # noqa: BLE001 - 缺模型/数据库时明确 BLOCKED
            print(f"BLOCKED: 无法执行 live 评测（{exc}）")
            return 2
        mode = f"live(profile={args.profile}, repeats={args.repeats})"

    scored, stabilities, covered = evaluate(cases, runs)
    if not scored:
        print("BLOCKED: 没有任何可用结果（fixtures 未覆盖标注集）")
        return 2
    dimensions = summarize(scored, stabilities)
    print(f"标注集覆盖: {covered}/{len(cases)} 条用例")
    _print_summary(dimensions, len(scored), mode)

    failed = sorted({item["id"] for item in scored if not item["structure"]})
    if failed:
        print("结构未通过用例: " + ", ".join(failed))
    weak = sorted(
        {
            item["id"]
            for item in scored
            if item["intent_type"] is False or item["subtasks"] is False
        }
    )
    if weak:
        print("类型/子任务未通过用例: " + ", ".join(weak))
    if args.json_out:
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
            "cases": len(cases),
            "covered": covered,
            "runs": len(scored),
            "dimensions": dimensions,
            "per_case": per_case_stats(scored),
            "failed_cases": failed,
        }
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"结果已写入 {args.json_out}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
