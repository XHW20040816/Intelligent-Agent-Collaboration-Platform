"""7.8 / 7.9 对照实验设施：任务集、对照执行、确定性评价与原始记录。

实施方案要求（阶段 0 + 阶段 5 + 11.6 / 11.7 / 12.3）：
- 基线（原版单节点调用）与扩展（AutoGen 规划审查 / CrewAI 文档流水线）
  在同一任务集上对照；
- 评价器必须是确定性的、可重复的（结构检查），LLM 审查者只用于
  "规划一次通过率" 的统一判定（基线与扩展共用同一审查标准）；
- 原始任务、模型输出、指标和失败样例逐条落盘（JSON），
  ``summary.json`` 汇总指标，供验收结论引用；
- 实验设施不写任何业务状态（Task/SubTask/Checkpoint）。

诚实性约定：summary 中的 backend 标签来自扩展实现的实际返回值
（``autogen-agentchat`` / ``crewai`` / ``builtin-*``），本模块不加工。
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

DATASETS_PATH = Path(__file__).with_name("experiment_datasets.json")
PlanCall = Callable[[list[dict]], Awaitable[str]]


def load_datasets() -> dict:
    with open(DATASETS_PATH, encoding="utf-8") as f:
        return json.load(f)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_record(record_dir: Path, name: str, payload: dict) -> Path:
    record_dir.mkdir(parents=True, exist_ok=True)
    path = record_dir / f"{name}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class _CountingModel:
    """包装 call_model：统计调用次数与字符量，作为成本代理指标。"""

    def __init__(self, call_model: PlanCall, budget_chars: int = 12000):
        self._inner = call_model
        self.calls = 0
        self.prompt_chars = 0
        self.completion_chars = 0
        self.budget_chars = budget_chars

    async def __call__(self, messages: list[dict]) -> str:
        self.calls += 1
        self.prompt_chars += sum(len(str(m.get("content") or "")) for m in messages)
        out = self._inner(messages)
        if asyncio.iscoroutine(out):
            out = await out
        text = str(out or "")[: self.budget_chars * 2]
        self.completion_chars += len(text)
        return text

    @property
    def usage(self) -> dict:
        return {
            "model_calls": self.calls,
            "prompt_chars": self.prompt_chars,
            "completion_chars": self.completion_chars,
        }


# ─── 基线实现（阶段 0 基线：原版单节点调用） ──────────────────────────


async def baseline_plan_once(topic: str, context: str, call_model: PlanCall, budget_chars: int = 12000) -> dict:
    """基线规划：单节点一次调用，无审查回路（对应 Flash 原版规划）。"""
    out = await call_model(
        [
            {"role": "system", "content": "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。"},
            {"role": "user", "content": f"需求：{topic}\n背景：{context[:budget_chars]}\n请给出分阶段可执行方案。"},
        ]
    )
    return {"plan": str(out or ""), "backend": "baseline-single-call", "model_calls": 1}


async def baseline_autogen_direct(
    topic: str,
    context: str,
    model_config,
    budget_chars: int = 12000,
) -> dict:
    """直接调用 AutoGen 的对照组：单个 AssistantAgent，一次回答。

    这是"直接用框架"的形态：没有 IACP 的规划者/审查者双角色、没有
    APPROVED 终止条件、没有结构化审查，也没有把审查结果回灌给规划者。
    用它和 extension 臂对比，才能回答"多出来的编排是否值得"，
    而不是只和裸模型比。
    """
    from autogen_agentchat.agents import AssistantAgent

    from app.pro.extensions import _autogen_model_client, _usage_from_autogen_messages

    client = _autogen_model_client(model_config)
    agent = AssistantAgent(
        "direct_assistant",
        model_client=client,
        system_message="你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。",
    )
    try:
        result = await agent.run(
            task=f"需求：{topic}\n背景：{context[:budget_chars]}\n请给出分阶段可执行方案。"
        )
    finally:
        try:
            await client.close()
        except Exception:
            pass

    messages = list(getattr(result, "messages", []) or [])
    plan_text = ""
    for msg in reversed(messages):
        content = getattr(msg, "content", "")
        if isinstance(content, str) and content.strip():
            plan_text = content
            break
    assistant_calls = len(
        [m for m in messages if getattr(m, "source", "") == "direct_assistant"]
    )
    return {
        "plan": plan_text,
        "backend": "autogen-direct",
        "model_calls": max(1, assistant_calls),
        "usage": _usage_from_autogen_messages(messages),
    }


async def baseline_document_once(description: str, context: str, call_model: PlanCall, budget_chars: int = 12000) -> dict:
    """基线文档：单节点一次调用，无多阶段流水线（对应 Flash 原版 Doc Agent）。"""
    out = await call_model(
        [
            {"role": "system", "content": "你是技术文档作者。只输出 Markdown 内容。"},
            {"role": "user", "content": f"需求：{description}\n背景：{context[:budget_chars]}\n请输出完整文档。"},
        ]
    )
    return {"document": str(out or ""), "backend": "baseline-single-call", "model_calls": 1}


# ─── 确定性评价器（可重复、不依赖 LLM） ───────────────────────────────


def judge_plan_structure(plan: str) -> dict:
    """方案结构完整性：分阶段、有具体步骤、非空。"""
    text = str(plan or "")
    lowered = text.lower()
    stage_markers = sum(
        lowered.count(k) for k in ("阶段", "stage", "phase", "第1步", "第2步", "第一步", "第二步")
    )
    checks = {
        "non_empty": len(text.strip()) >= 50,
        "has_stages": stage_markers >= 2,
        "bounded": len(text) <= 20000,
    }
    return {"passed": all(checks.values()), "checks": checks, "stage_markers": stage_markers}


def judge_document_structure(document: str, required_sections: list[str] | None = None) -> dict:
    """文档结构完整性：必需章节、Markdown 标题、长度。"""
    text = str(document or "")
    sections_found: dict[str, bool] = {}
    for sec in required_sections or []:
        sections_found[sec] = sec in text
    checks = {
        "non_empty": len(text.strip()) >= 100,
        "has_markdown_headers": text.count("#") >= 2,
        "required_sections": all(sections_found.values()) if sections_found else True,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "sections_found": sections_found,
    }


JUDGE_VERSION = "plan-acceptance-v3"


async def judge_plan_acceptance(topic: str, plan: str, call_model: PlanCall) -> dict:
    """统一审查标准判定规划是否可接受（基线与扩展共用）。

    判定口径是"能否进入执行阶段"，不是"实现细节是否全部展开"：
    否则所有臂都会因为缺少 ack 时机、缓存失效等执行期细节被判 0/6，
    形成地板效应，反而失去区分度。阻断性缺陷才拒绝。
    """
    review = await call_model(
        [
            {
                "role": "system",
                "content": (
                    "你是方案评审者，判定方案能否进入执行阶段。\n"
                    "标准：覆盖核心决策（范围、关键数据模型或接口、主要失败处理、"
                    "验收方式）即可通过；实现细节允许在执行阶段补齐。\n"
                    "只有当存在会导致返工的阻断性缺陷（需求理解错误、关键约束遗漏、"
                    "方案不可执行）时才拒绝，并列出阻断项。\n"
                    "最后一行必须只写 APPROVED 或 NOT APPROVED。"
                ),
            },
            {"role": "user", "content": f"需求：{topic}\n方案：{plan[:8000]}\n请给出结论。"},
        ]
    )
    text = str(review or "")
    from app.pro.extensions import _review_accepted

    return {
        "accepted": _review_accepted(text),
        "review": text[:2000],
        "judge_version": JUDGE_VERSION,
    }


# ─── 7.8 规划对照实验 ────────────────────────────────────────────────


async def repair_plan_once(
    topic: str,
    context: str,
    plan: str,
    review: str,
    call_model: PlanCall,
    budget_chars: int = 12000,
) -> str:
    """把外部审查意见回灌给规划者，产出修订方案（自愈重试的规划级消融）。"""
    return await call_model(
        [
            {
                "role": "system",
                "content": "你是任务规划者。根据审查意见修订方案，只输出修订后的完整方案，不要解释。",
            },
            {
                "role": "user",
                "content": (
                    f"需求：{topic}\n背景：{context[:budget_chars]}\n\n"
                    f"上一版方案：\n{plan[:budget_chars]}\n\n"
                    f"审查意见：\n{review[:2000]}\n\n请输出修订后的完整方案。"
                ),
            },
        ]
    )


async def run_planning_experiment(
    call_model: PlanCall,
    record_dir: str | Path,
    tasks: list[dict] | None = None,
    max_rounds: int | None = None,
    model_config=None,
    with_repair: bool = False,
) -> dict:
    """规划对照：裸模型 / 直接 AutoGen / IACP 编排（可选自愈重试）对比。

    - baseline：单次裸模型调用；
    - direct：直接调用 AutoGen（单 Agent、无审查回路）——回答"直接用框架"值多少；
    - extension：IACP 的规划者/审查者讨论与 APPROVED 终止（AutoGen 或内置降级）；
    - extension_repair（--with-repair）：extension 被外部审查拒绝后，把审查
      意见回灌给规划者修订一次再复核。这是"自愈/重试"机制的规划级消融：
      它区分"首轮就把方案写对"和"失败后能修回来"，后者才是编排的价值所在。

    direct 只在传入 model_config 且 autogen 可用时出现，旧调用方行为不变。
    指标：acceptance_rate（统一审查者接受率）、first_pass_rate（扩展侧首轮
    通过率）、cost_per_accepted（单位成功任务模型调用数）、耗时。每个任务
    逐条写原始记录（含 transcript 与失败样例）。
    """
    from app.pro.extensions import autogen_available, plan_with_review

    ds = load_datasets()
    tasks = tasks or ds["planning_tasks"]
    rounds_limit = max(1, min(max_rounds or settings_max_rounds(), 5))
    record_dir = Path(record_dir)
    run_id = f"planning-{uuid.uuid4().hex[:8]}"
    arm_names = ["baseline", "extension"]
    if model_config is not None and autogen_available():
        arm_names = ["baseline", "direct", "extension"]
    if with_repair:
        arm_names.append("extension_repair")
    arms = {
        name: {"passed": 0, "first_pass": 0, "calls": 0, "duration": 0.0, "failed": 0}
        for name in arm_names
    }

    for task in tasks:
        for arm in arm_names:
            counter = _CountingModel(call_model)
            started = time.monotonic()
            record: dict = {
                "run_id": run_id,
                "arm": arm,
                "dataset_version": ds["dataset_version"],
                "task_id": task["task_id"],
                "topic": task["topic"],
                "started_at": _utcnow(),
            }
            # 必须先初始化：任一臂在返回方案前抛异常（模型 401/超时）时，
            # 异常分支后面仍会执行 judge_plan_structure(plan_text)，
            # 否则 UnboundLocalError 会把整个实验进程带崩。
            plan_text = ""
            try:
                if arm == "baseline":
                    base = await baseline_plan_once(task["topic"], task["context"], counter)
                    plan_text = base["plan"]
                    record["backend"] = base["backend"]
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, counter)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                elif arm == "direct":
                    direct = await baseline_autogen_direct(
                        task["topic"], task["context"], model_config
                    )
                    plan_text = direct["plan"]
                    record["backend"] = direct["backend"]
                    # 框架内部调用不经过 counter，按实际消息数补记，成本口径一致
                    counter.calls += int(direct.get("model_calls") or 1)
                    record["usage_framework"] = direct.get("usage") or {}
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, counter)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                else:
                    ext = await plan_with_review(
                        task["topic"],
                        task["context"],
                        counter,
                        max_rounds=rounds_limit,
                        model_config=model_config,
                    )
                    plan_text = ext["plan"]
                    record["backend"] = ext["backend"]
                    record["rounds"] = ext["rounds"]
                    record["accepted_internal"] = ext["accepted"]
                    record["degraded"] = ext.get("degraded") or ""
                    record["transcript"] = ext.get("transcript") or []
                    # AutoGen 群聊走自己的客户端，不经过 counter；按实际消息数
                    # 补记，否则 extension 的成本会只剩评审那一次调用，和
                    # direct/baseline 不可比（会把编排算得异常便宜）。
                    if ext.get("backend") == "autogen-agentchat":
                        counter.calls += int(ext.get("model_calls") or 0)
                    record["usage_framework"] = ext.get("usage") or {}
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, counter)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                    if arm == "extension":
                        record["first_pass"] = bool(ext["accepted"] and ext["rounds"] <= 1)
                        if record["first_pass"]:
                            arms["extension"]["first_pass"] += 1
                    if arm == "extension_repair" and not accepted:
                        # 首轮被审查拒绝：把意见回灌修订一次，再走同一审查者。
                        repaired = await repair_plan_once(
                            task["topic"],
                            task["context"],
                            plan_text,
                            verdict["review"],
                            counter,
                        )
                        record["repaired"] = True
                        record["plan_before_repair"] = plan_text[:4000]
                        plan_text = repaired
                        verdict = await judge_plan_acceptance(
                            task["topic"], plan_text, counter
                        )
                        accepted = bool(verdict["accepted"]) and judge_plan_structure(
                            plan_text
                        )["passed"]
                        record["review"] = verdict["review"]
                if accepted:
                    arms[arm]["passed"] += 1
            except Exception as exc:  # noqa: BLE001 - 失败样例也是实验产出
                logger.warning(f"[Experiment] 规划任务 {task['task_id']}/{arm} 失败: {exc}")
                record["error"] = f"{type(exc).__name__}: {exc}"[:500]
                arms[arm]["failed"] += 1
                accepted = False
            arms[arm]["calls"] += counter.calls
            arms[arm]["duration"] += time.monotonic() - started
            record["accepted"] = accepted
            record["structure"] = judge_plan_structure(plan_text)
            record["plan"] = plan_text
            record["usage"] = counter.usage
            record["duration_seconds"] = round(time.monotonic() - started, 3)
            write_record(record_dir, f"{run_id}-{task['task_id']}-{arm}", record)

    summary = _build_summary(run_id, "planning", ds["dataset_version"], tasks, arms, record_dir, rounds_limit)
    write_record(record_dir, f"{run_id}-summary", summary)
    return summary


# ─── 7.9 文档对照实验 ────────────────────────────────────────────────


async def run_document_experiment(
    call_model: PlanCall,
    record_dir: str | Path,
    tasks: list[dict] | None = None,
    model_config=None,
) -> dict:
    """文档对照：基线单次生成 vs 扩展（CrewAI / 内置四阶段流水线）。

    指标：structure_pass_rate（确定性结构校验通过率）、
    cost_per_passing（单位合格文档模型调用数）、耗时。
    """
    from app.pro.extensions import generate_document

    ds = load_datasets()
    tasks = tasks or ds["document_tasks"]
    record_dir = Path(record_dir)
    run_id = f"document-{uuid.uuid4().hex[:8]}"
    arms = {"baseline": {"passed": 0, "calls": 0, "duration": 0.0, "failed": 0},
            "extension": {"passed": 0, "calls": 0, "duration": 0.0, "failed": 0}}

    for task in tasks:
        for arm in ("baseline", "extension"):
            counter = _CountingModel(call_model)
            started = time.monotonic()
            record: dict = {
                "run_id": run_id,
                "arm": arm,
                "dataset_version": ds["dataset_version"],
                "task_id": task["task_id"],
                "task_type": task.get("task_type"),
                "started_at": _utcnow(),
            }
            try:
                if arm == "baseline":
                    base = await baseline_document_once(task["description"], task["context"], counter)
                    doc_text = base["document"]
                    record["backend"] = base["backend"]
                else:
                    ext = await generate_document(
                        task["description"],
                        task["context"],
                        counter,
                        model_config=model_config,
                    )
                    doc_text = next(iter(ext["files"].values()), "")
                    record["backend"] = ext["pipeline"]
                    record["stages"] = ext.get("stages")
                    record["stage_outputs"] = ext.get("stage_outputs")
                    record["degraded"] = ext.get("degraded") or ""
                    # 与规划侧同理：CrewAI 内部调用不经过 counter，按实际
                    # 阶段数补记；内置流水线已由 counter 统计，不能重复加。
                    if ext.get("pipeline") == "crewai":
                        counter.calls += int(ext.get("model_calls") or 0)
                    record["usage_framework"] = ext.get("usage") or {}
                structure = judge_document_structure(doc_text, task.get("required_sections"))
                passed = structure["passed"]
                if passed:
                    arms[arm]["passed"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[Experiment] 文档任务 {task['task_id']}/{arm} 失败: {exc}")
                record["error"] = f"{type(exc).__name__}: {exc}"[:500]
                arms[arm]["failed"] += 1
                structure = {"passed": False, "checks": {}, "sections_found": {}}
                doc_text = ""
            arms[arm]["calls"] += counter.calls
            arms[arm]["duration"] += time.monotonic() - started
            record["structure_passed"] = passed
            record["structure"] = structure
            record["document"] = doc_text
            record["usage"] = counter.usage
            record["duration_seconds"] = round(time.monotonic() - started, 3)
            write_record(record_dir, f"{run_id}-{task['task_id']}-{arm}", record)

    summary = _build_summary(run_id, "document", ds["dataset_version"], tasks, arms, record_dir)
    write_record(record_dir, f"{run_id}-summary", summary)
    return summary


# ─── 汇总 ────────────────────────────────────────────────────────────


def settings_max_rounds() -> int:
    from app.config import settings

    return int(settings.pro_autogen_max_rounds)


def _build_summary(
    run_id: str,
    kind: str,
    dataset_version: str,
    tasks: list[dict],
    arms: dict,
    record_dir: Path,
    rounds_limit: int | None = None,
) -> dict:
    n = max(1, len(tasks))
    summary: dict = {
        "run_id": run_id,
        "kind": kind,
        "dataset_version": dataset_version,
        "tasks_total": len(tasks),
        "started_at": _utcnow(),
        "record_dir": str(record_dir),
        "arms": {},
    }
    if rounds_limit is not None:
        summary["max_rounds"] = rounds_limit
    if kind == "planning":
        summary["judge_version"] = JUDGE_VERSION
    for arm, m in arms.items():
        passed = m["passed"]
        summary["arms"][arm] = {
            "passed": passed,
            "failed": m["failed"],
            "pass_rate": round(passed / n, 4),
            "model_calls_total": m["calls"],
            "cost_per_accepted": round(m["calls"] / passed, 3) if passed else None,
            "duration_seconds": round(m["duration"], 3),
        }
    if kind == "planning" and "extension" in arms:
        summary["arms"]["extension"]["first_pass_rate"] = None
    # first_pass 已在记录中逐任务写入；汇总里补算
    if kind == "planning":
        first_pass_files = sorted(record_dir.glob(f"{run_id}-*-extension.json"))
        fp = 0
        for p in first_pass_files:
            try:
                if json.loads(p.read_text(encoding="utf-8")).get("first_pass"):
                    fp += 1
            except Exception:
                continue
        summary["arms"]["extension"]["first_pass_rate"] = round(fp / n, 4) if first_pass_files else None
    if kind == "planning" and "extension_repair" in arms:
        repaired = recovered = 0
        for p in sorted(record_dir.glob(f"{run_id}-*-extension_repair.json")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if rec.get("repaired"):
                repaired += 1
                if rec.get("accepted"):
                    recovered += 1
        summary["repair"] = {
            "repaired": repaired,
            "recovered": recovered,
            "recovery_rate": round(recovered / repaired, 4) if repaired else None,
        }
    summary["verdict_note"] = (
        "验收结论须在真实模型运行后填写：扩展验收要求通过率不低于基线且"
        "单位成功任务成本不高于基线（11.6/11.7）；本文件只呈现实测数据。"
    )
    return summary
