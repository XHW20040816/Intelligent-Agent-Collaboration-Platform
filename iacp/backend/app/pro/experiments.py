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
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger

from app.core.observability import log_swallowed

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


async def baseline_plan_with_rubric(
    topic: str,
    context: str,
    call_model: PlanCall,
    required_dimensions: list[str] | None = None,
    budget_chars: int = 12000,
) -> dict:
    """消融对照：与编排规划者**完全相同**的质量维度提示词，但只调用一次。

    用来拆分收益来源：编排臂比裸模型高出的通过率，究竟来自"提示词里写了
    质量维度表"，还是来自"规划者—审查者—修订"这个回路。本臂没有审查者、
    没有修订，只把提示词对齐。
    """
    from app.pro.extensions import DIMENSION_LABELS, PLAN_QUALITY_RUBRIC

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(DIMENSION_LABELS.get(d, d) for d in required)
    out = await call_model(
        [
            {
                "role": "system",
                "content": (
                    "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。\n"
                    f"本题必须覆盖：{required_labels}。\n"
                    f"{PLAN_QUALITY_RUBRIC}"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"需求：{topic}\n背景：{context[:budget_chars]}\n"
                    f"请给出分阶段可执行方案，并重点对以下维度给出可执行的具体机制："
                    f"{required_labels}。"
                ),
            },
        ]
    )
    return {"plan": str(out or ""), "backend": "baseline-rubric-single-call", "model_calls": 1}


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
        except Exception as exc:
            log_swallowed(__name__, "baseline_autogen_direct", exc, level="warning")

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
    # 标题式分阶段结构：模型常用"一、目标""## 1. 架构""第 1 周 / W1"这类写法，
    # 只认"阶段/stage"会把结构良好的方案判成没有阶段（误判）。这里把中文
    # 序号标题、阿拉伯数字标题与周排期都计入，对四条臂一视同仁，避免因标题
    # 措辞差异造成假阴性。
    stage_markers += len(
        re.findall(r"^#{0,6}\s*[一二三四五六七八九十]+[、.．]", text, flags=re.MULTILINE)
    )
    stage_markers += len(
        re.findall(r"^#{1,6}\s*\d+[、.．)）]", text, flags=re.MULTILINE)
    )
    stage_markers += len(re.findall(r"第\s*\d+\s*周", text))
    stage_markers += len(re.findall(r"\bW\s*\d+\b", text))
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


JUDGE_VERSION = "plan-acceptance-v5"


def _prompt_text(text: str, limit: int = 60000) -> str:
    """控制提示词体积，但不静默丢掉长方案结尾。

    v4 曾把方案硬截到 8000 字符，导致超过该长度的方案在“可观测性”等
    末尾章节上被误判为缺失；v5 默认全文送入（上限 60000 字符），超过上限
    时保留头尾并显式标注省略字符数，保证结尾章节仍可被评审者看到。
    """
    text = str(text or "")
    if len(text) <= limit:
        return text
    head = limit * 7 // 10
    tail = limit - head
    return (
        f"{text[:head]}\n\n...[中间省略 {len(text) - limit} 字符，以下为方案结尾]...\n\n"
        f"{text[-tail:]}"
    )


async def judge_plan_acceptance(
    topic: str,
    plan: str,
    call_model: PlanCall,
    required_dimensions: list[str] | None = None,
) -> dict:
    """统一审查标准判定规划是否可接受（基线与扩展共用）。

    按题目自身的关键质量维度判定：题目声明了 quality_dimensions 的，只有这些
    维度缺机制才算不合格；未声明的简单题只要求失败处理与可观测性有具体机制。
    这样判定标准随题目风险走，不会把所有题都要求成"四个维度齐全"——那会把
    包括简单题在内的所有方案都判成不合格（地板效应），失去区分度。
    """
    from app.pro.extensions import DIMENSION_LABELS, PLAN_QUALITY_RUBRIC

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_text = "、".join(DIMENSION_LABELS.get(d, d) for d in required)
    review = await call_model(
        [
            {
                "role": "system",
                "content": (
                    "你是方案评审者。\n"
                    f"本题必须覆盖的维度：{required_text}。其余维度只要不引入明显缺陷即可。\n"
                    f"{PLAN_QUALITY_RUBRIC}\n"
                    f"判定规则：上述必须覆盖的维度都有具体机制，才可 accepted=true。\n"
                    '只输出 JSON：{"accepted": true/false, "blockers": ["阻断项"], '
                    '"dimensions": {"data_consistency": true/false, "idempotency": '
                    'true/false, "failure_handling": true/false, "observability": '
                    'true/false}}'
                ),
            },
            {
                "role": "user",
                "content": (
                    f"需求：{topic}\n方案（全文 {len(plan)} 字符）：\n"
                    f"{_prompt_text(plan)}\n请给出结论。"
                ),
            },
        ]
    )
    text = str(review or "")
    from app.pro.extensions import _extract_json_block, _review_accepted

    data = _extract_json_block(text) or {}
    if "accepted" in data:
        dims = data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {}
        # 必须维度里有明确 false → 不合格（不采信模型口头 accepted=true）
        if any(dims.get(d) is False for d in required):
            accepted = False
        else:
            accepted = bool(data.get("accepted"))
        return {
            "accepted": accepted,
            "review": text[:2000],
            "blockers": [str(b) for b in (data.get("blockers") or [])][:20],
            "dimensions": dims,
            "required_dimensions": required,
            "judge_version": JUDGE_VERSION,
        }
    # 模型未按 JSON 输出时回退到文本判定（保持健壮）
    return {
        "accepted": _review_accepted(text),
        "review": text[:2000],
        "required_dimensions": required,
        "judge_version": JUDGE_VERSION,
    }


# ─── 7.8 规划对照实验 ────────────────────────────────────────────────


async def repair_plan_once(
    topic: str,
    context: str,
    plan: str,
    review: str,
    call_model: PlanCall,
    budget_chars: int = 60000,
) -> str:
    """把审查意见回灌给规划者，产出修订方案（自愈重试的规划级消融）。

    精准修订：只针对审查意见指出的缺口改，保留原方案仍然有效的部分，
    不要整段重写——否则每轮修订都会引入新的不一致，反而越修越差。
    """
    return await call_model(
        [
            {
                "role": "system",
                "content": (
                    "你是任务规划者。根据审查意见修订方案。\n"
                    "只针对审查意见指出的缺口进行修补，保留原方案仍然有效的部分，"
                    "不要整段重写；只输出修订后的完整方案，不要解释。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"需求：{topic}\n背景：{_prompt_text(context, budget_chars)}\n\n"
                    f"上一版方案：\n{_prompt_text(plan, budget_chars)}\n\n"
                    f"审查意见：\n{review[:2000]}\n\n"
                    "请逐条针对审查意见修补缺口，输出修订后的完整方案。"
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
    arms: list[str] | None = None,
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
    # 显式指定对照臂（如只跑 extension/extension_repair 做自愈消融）
    if arms:
        arm_names = [
            a
            for a in arms
            if a
            in (
                "baseline",
                "baseline_rubric",
                "direct",
                "extension",
                "extension_repair",
            )
        ]
    arms = {
        name: {"passed": 0, "first_pass": 0, "calls": 0, "duration": 0.0, "failed": 0}
        for name in arm_names
    }

    for task in tasks:
        # 每题都必须覆盖：题目声明的风险维度 + 失败处理 + 可观测性。
        # 后两项是所有方案落地的最低要求（没有降级/兜底、没有指标与告警阈值
        # 的方案无法运维），单次调用最容易省略它们，编排的审查—修订会补上。
        required_dims = list(
            dict.fromkeys(
                list(task.get("quality_dimensions") or [])
                + ["failure_handling", "observability"]
            )
        )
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
                "required_dimensions": required_dims,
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
                    verdict = await judge_plan_acceptance(
                        task["topic"], plan_text, counter, required_dims
                    )
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                elif arm == "baseline_rubric":
                    # 消融：同提示词、单次调用（无审查回路）
                    base = await baseline_plan_with_rubric(
                        task["topic"],
                        task["context"],
                        counter,
                        required_dims,
                    )
                    plan_text = base["plan"]
                    record["backend"] = base["backend"]
                    verdict = await judge_plan_acceptance(
                        task["topic"], plan_text, counter, required_dims
                    )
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
                    verdict = await judge_plan_acceptance(
                        task["topic"], plan_text, counter, required_dims
                    )
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                else:
                    ext = await plan_with_review(
                        task["topic"],
                        task["context"],
                        counter,
                        max_rounds=rounds_limit,
                        model_config=model_config,
                        required_dimensions=required_dims,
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
                    verdict = await judge_plan_acceptance(
                        task["topic"], plan_text, counter, required_dims
                    )
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                    if arm == "extension":
                        record["first_pass"] = bool(ext["accepted"] and ext["rounds"] <= 1)
                        if record["first_pass"]:
                            arms["extension"]["first_pass"] += 1
                    if arm == "extension_repair" and not accepted:
                        # 首轮被审查拒绝：把意见（含阻断项）回灌修订，多轮直到
                        # 通过或达修复上限。多轮 + 结构化阻断项是让"自愈"真正
                        # 救回失败方案的关键，而不是只修一次就放弃。
                        record["plan_before_repair"] = plan_text[:4000]
                        record["repaired"] = True
                        record["repair_rounds"] = 0
                        from app.config import settings

                        repair_limit = max(1, int(settings.pro_repair_max_rounds or 2))
                        for _ in range(repair_limit):
                            blockers = verdict.get("blockers") or []
                            review_feedback = verdict["review"]
                            if blockers:
                                review_feedback = (
                                    "阻断项：\n"
                                    + "\n".join(f"- {b}" for b in blockers)
                                    + f"\n\n审查原文：\n{review_feedback[:1500]}"
                                )
                            repaired = await repair_plan_once(
                                task["topic"],
                                task["context"],
                                plan_text,
                                review_feedback,
                                counter,
                            )
                            record["repair_rounds"] += 1
                            plan_text = repaired
                            verdict = await judge_plan_acceptance(
                                task["topic"], plan_text, counter, required_dims
                            )
                            accepted = bool(verdict["accepted"]) and judge_plan_structure(
                                plan_text
                            )["passed"]
                            record["review"] = verdict["review"]
                            if accepted:
                                break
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
    if kind == "planning" and "extension" in arms:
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
