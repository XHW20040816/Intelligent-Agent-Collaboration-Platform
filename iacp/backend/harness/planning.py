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
import hashlib
import json
import os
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

# 角色 → 智能体类型：模型混合消融按这张表把"角色"映射到已注册 Agent 的模型。
# 依据是 experiments/intent-eval/agent-model-assignment.json（4 模型 × 30 题 × 2 次
# 的意图解析评测结论），不是手工指定：plan_agent=deepseek-v4-pro、
# review_agent=qwen-flash、test_agent=mimo、doc_agent=deepseek-flash。
ROLE_TO_AGENT = {"planner": "plan_agent", "reviewer": "review_agent", "repairer": "plan_agent"}
ASSIGNMENT_PATH = Path(__file__).resolve().parents[2] / "experiments" / "intent-eval" / "agent-model-assignment.json"


def assignment_path() -> Path:
    """实际使用的指派文件路径；`IACP_MODEL_ASSIGNMENT` 可指向等价结构的替代文件。

    用途：主模型不可用时（如余额耗尽 402），用一份同结构、同来源口径的替代
    指派跑阶梯，而不是手工改代码里的映射——记录里 basis 会写清用的是哪个文件。
    """
    override = os.environ.get("IACP_MODEL_ASSIGNMENT", "").strip()
    return Path(override) if override else ASSIGNMENT_PATH


def load_model_assignment() -> dict[str, str]:
    """读取"角色 → 模型名"的既有依据；文件缺失或损坏时返回空表（实验照跑）。"""
    try:
        data = json.loads(assignment_path().read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 缺证据文件不能阻断实验
        log_swallowed(__name__, "load_model_assignment", exc, level="warning")
        return {}
    assignment = data.get("assignment")
    if not isinstance(assignment, dict):
        return {}
    roles: dict[str, str] = {}
    for role, agent_type in ROLE_TO_AGENT.items():
        model = str(assignment.get(agent_type) or "").strip()
        if model:
            roles[role] = model
    return roles


def call_model_label(call_model) -> str:
    """取调用函数标注的模型名（run_experiments 里按模型名建闭包时挂上）。"""
    return str(getattr(call_model, "model_name", "") or "unknown")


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
    def model_name(self) -> str:
        """透传内层调用函数的模型标注，供实验记录写 judge_model / role_models。"""
        return call_model_label(self._inner)

    @property
    def usage(self) -> dict:
        return {
            "model_calls": self.calls,
            "prompt_chars": self.prompt_chars,
            "completion_chars": self.completion_chars,
        }


# ─── 技能注入（离线复现生产路径） ──────────────────────────────────────
#
# 技能消融臂要回答的问题是"技能注入本身值多少"，所以技能块必须由**生产代码**
# 生成（`build_skills_prompt`：核心技能按 CORE_SKILLS 选取、单条与总量都按生产
# 预算截断），而不是在这里另写一份技能文案。技能源取自 `seeds/skills-seed.json`
# ——由 `skill_configs` 表导出的初始化快照，因此离线可复现、不需要 DB 或网络。

SKILLS_SEED = Path(__file__).resolve().parents[1] / "seeds" / "skills-seed.json"


def _load_skill_sources_from_seed(agent_type: str) -> list[dict]:
    """从初始化快照装载技能（`skill_configs` 的导出物，离线复算用）。

    快照里的 `content` 已是剥离 frontmatter 的正文，`config.agent_types` 是表里的
    权威角色映射；老快照缺这个键时回退代码里的 `DEFAULT_AGENT_TYPES`。
    """
    from app.core.skill_loader import DEFAULT_AGENT_TYPES

    if not SKILLS_SEED.is_file():
        return []
    payload = json.loads(SKILLS_SEED.read_text(encoding="utf-8"))
    selected: list[dict] = []
    for item in payload.get("skills") or []:
        name = str(item.get("name") or "").strip()
        body = str(item.get("content") or "").strip()
        if not name or not body:
            continue
        config = item.get("config") or {}
        allowed = config.get("agent_types") or DEFAULT_AGENT_TYPES.get(name)
        if allowed and agent_type not in allowed:
            continue
        selected.append(
            {
                "name": name,
                "content": body,
                "display_name": item.get("display_name") or name,
                "aliases": [],
            }
        )
    return selected


def _load_skill_sources_from_db(agent_type: str) -> list[dict]:
    """从 `skill_configs` 表装载技能（与生产 `get_skills_system_prompt` 同一读取路径）。

    这是"实验测的就是线上注入的那一版"的前提：表是运行时真源，运营在前端改正文
    或开关，实验必须跟着变。目录只在没有数据库时兜底。
    """
    from app.core.skill_loader import load_enabled_skills
    from app.db import async_session, engine

    async def _run() -> list[dict]:
        try:
            async with async_session() as db:
                return await load_enabled_skills(db, agent_type=agent_type)
        finally:
            await engine.dispose()

    return asyncio.run(_run())


def load_skill_sources(agent_type: str = "plan_agent", source: str = "files") -> list[dict]:
    """按生产过滤口径装载技能源。

    `source`：
    - `"files"`（默认）：读 `seeds/skills-seed.json`（表的导出快照）。离线可复现、
      不依赖 DB，是实验复算的默认口径；快照与表是否一致用
      `python scripts/export_skills_seed.py --check` 查。
    - `"db"`：读 `skill_configs` 表——要证明"线上这一版技能"的效果时用它。
    """
    if source == "db":
        return _load_skill_sources_from_db(agent_type)
    if source != "files":
        raise ValueError(f"未知的技能源: {source}")
    return _load_skill_sources_from_seed(agent_type)


def _skills_digest(skills: list[dict]) -> str:
    """技能源指纹：按名字排序后对 name + 正文做 sha256。

    作用是把"这条实验用的是哪一版技能正文"钉成可比对的字符串——目录与表一旦
    漂移（`seed_skills.py --check` 能查出来），指纹也会变，实验记录不会含混。
    """
    payload = "\n\n".join(f"{s['name']}\n{s.get('content', '')}" for s in sorted(skills, key=lambda x: x["name"]))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_skill_block(
    topic: str,
    agent_type: str = "plan_agent",
    only: tuple[str, ...] | None = None,
    source: str = "files",
) -> tuple[str, dict]:
    """生成与执行链同源的前置技能块，并返回可审计的元信息。

    返回空块时附 `degraded` 原因，实验记录里照实写，不静默变成"技能无效"。
    `source="db"` 时从 `skill_configs` 表读（线上那一版），失败会退回快照并在
    元信息里标 `degraded`，不会假装读到了表。
    """
    from app.core.skill_loader import CORE_SKILLS, build_skills_prompt

    used_source = source
    try:
        skills = load_skill_sources(agent_type, source=source)
    except Exception as exc:  # noqa: BLE001 - 连不上库属于环境问题，要降级不要中断
        if source != "db":
            raise
        used_source = "files"
        logger.warning(f"[skills] 从技能表装载失败，回退初始化快照：{exc}")
        skills = load_skill_sources(agent_type, source="files")
    if not skills:
        return "", {
            "agent_type": agent_type,
            "skills_available": 0,
            "skill_source": used_source,
            "degraded": f"技能源缺失：{source if source == 'db' else SKILLS_SEED}",
        }
    core = [name for name in CORE_SKILLS.get(agent_type, ()) if any(s["name"] == name for s in skills)]
    if only:
        # 技能对齐消融：只保留指定技能（如把 brainstorming 这类交互式流程技能
        # 摘掉，只留"计划结构"规范），用来区分"技能是否有用"和"技能是否对口"。
        skills = [s for s in skills if s["name"] in only]
        core = [name for name in core if name in only]
        if not skills:
            return "", {
                "agent_type": agent_type,
                "skills_available": 0,
                "core_skills": core,
                "skill_only": list(only),
                "skill_source": used_source,
                "degraded": f"指定技能不在技能库：{list(only)}",
            }
    block = build_skills_prompt(skills, query=topic, priority=core)
    return block, {
        "agent_type": agent_type,
        "skills_available": len(skills),
        "core_skills": core,
        "chars": len(block),
        "skill_only": list(only or ()),
        # 让每条实验记录自带"技能从哪来、是哪一版"，事后可复核
        "skill_source": used_source,
        "skills_sha256": _skills_digest(skills),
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


def _rubric_arm_messages(
    topic: str,
    context: str,
    required_labels: str,
    budget_chars: int,
    skill_block: str = "",
) -> list[dict]:
    """rubric 系对照臂共用的提示词构造器。

    `baseline_rubric` 与 `baseline_rubric_skill` **必须走同一个构造器**，
    两者只在 skill_block 上有差别；否则"技能增量"里会混进提示词措辞差异，
    结论就不可归因了。

    技能块放在 system prompt 最前面，与执行链 `_skills + "\\n" + prompt`
    的拼装顺序一致（`execution_engine` 里技能就是前置的）。
    """
    from app.pro.extensions import PLAN_QUALITY_RUBRIC

    system = (
        "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。\n"
        f"本题必须覆盖：{required_labels}。\n"
        f"{PLAN_QUALITY_RUBRIC}"
    )
    if skill_block:
        system = f"{skill_block}\n{system}"
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": (
                f"需求：{topic}\n背景：{context[:budget_chars]}\n"
                f"请给出分阶段可执行方案，并重点对以下维度给出可执行的具体机制："
                f"{required_labels}。"
            ),
        },
    ]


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
    from app.pro.extensions import DIMENSION_LABELS

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(DIMENSION_LABELS.get(d, d) for d in required)
    out = await call_model(_rubric_arm_messages(topic, context, required_labels, budget_chars))
    return {"plan": str(out or ""), "backend": "baseline-rubric-single-call", "model_calls": 1}


async def baseline_plan_with_rubric_skill(
    topic: str,
    context: str,
    call_model: PlanCall,
    required_dimensions: list[str] | None = None,
    budget_chars: int = 12000,
    only: tuple[str, ...] | None = None,
) -> dict:
    """技能消融臂：rubric 提示词 + 生产同一条技能注入路径，仍然只调用一次。

    与 `baseline_rubric` 的唯一差别是 system prompt 前面多了技能块，且技能块
    由生产代码 `build_skills_prompt` 生成（核心技能按 `CORE_SKILLS` 选取、
    单条与总量都按生产预算截断）。这样测的是"技能注入"本身，不是另写一份
    技能文案。
    """
    from app.pro.extensions import DIMENSION_LABELS

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(DIMENSION_LABELS.get(d, d) for d in required)
    skill_block, skill_meta = build_skill_block(topic, only=only)
    out = await call_model(_rubric_arm_messages(topic, context, required_labels, budget_chars, skill_block))
    return {
        "plan": str(out or ""),
        "backend": "baseline-rubric-skill-single-call",
        "model_calls": 1,
        "skill_block_chars": len(skill_block),
        "skills": skill_meta,
    }


async def baseline_plan_with_skill_only(
    topic: str,
    context: str,
    call_model: PlanCall,
    budget_chars: int = 12000,
    only: tuple[str, ...] | None = None,
) -> dict:
    """纯技能臂：只有技能块，没有质量维度表（rubric）。

    存在理由：`baseline_rubric` 在主基座上已把统一判据顶到 1.000，"rubric +
    技能"与"rubric"的差值恒为 0，技能层永远拿不到可测空间（天花板效应）。
    本臂把规范层撤掉，让技能成为唯一的干预项，测的是"技能本身带来的产出形态
    与通过率变化"，与 `baseline`（两者都没有）配对才是技能层的干净对照。
    """
    skill_block, skill_meta = build_skill_block(topic, only=only)
    system = "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。"
    if skill_block:
        system = f"{skill_block}\n{system}"
    out = await call_model(
        [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (f"需求：{topic}\n背景：{context[:budget_chars]}\n请给出分阶段可执行方案。"),
            },
        ]
    )
    return {
        "plan": str(out or ""),
        "backend": "baseline-skill-single-call",
        "model_calls": 1,
        "skill_block_chars": len(skill_block),
        "skills": skill_meta,
    }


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
        result = await agent.run(task=f"需求：{topic}\n背景：{context[:budget_chars]}\n请给出分阶段可执行方案。")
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
    assistant_calls = len([m for m in messages if getattr(m, "source", "") == "direct_assistant"])
    return {
        "plan": plan_text,
        "backend": "autogen-direct",
        "model_calls": max(1, assistant_calls),
        "usage": _usage_from_autogen_messages(messages),
    }


async def baseline_document_once(
    description: str, context: str, call_model: PlanCall, budget_chars: int = 12000
) -> dict:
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
    stage_markers = sum(lowered.count(k) for k in ("阶段", "stage", "phase", "第1步", "第2步", "第一步", "第二步"))
    # 标题式分阶段结构：模型常用"一、目标""## 1. 架构""第 1 周 / W1"这类写法，
    # 只认"阶段/stage"会把结构良好的方案判成没有阶段（误判）。这里把中文
    # 序号标题、阿拉伯数字标题与周排期都计入，对四条臂一视同仁，避免因标题
    # 措辞差异造成假阴性。
    stage_markers += len(re.findall(r"^#{0,6}\s*[一二三四五六七八九十]+[、.．]", text, flags=re.MULTILINE))
    stage_markers += len(re.findall(r"^#{1,6}\s*\d+[、.．)）]", text, flags=re.MULTILINE))
    stage_markers += len(re.findall(r"第\s*\d+\s*周", text))
    stage_markers += len(re.findall(r"\bW\s*\d+\b", text))
    checks = {
        "non_empty": len(text.strip()) >= 50,
        "has_stages": stage_markers >= 2,
        "bounded": len(text) <= 20000,
    }
    return {"passed": all(checks.values()), "checks": checks, "stage_markers": stage_markers}


SKILL_ADHERENCE_VERSION = "skill-adherence-v1"


def judge_skill_adherence(plan: str, contract: str = "plan-writing") -> dict:
    """技能依从度：只测"是否按技能契约写出来了"，不测方案本身对不对。

    为什么必须另立指标：`baseline_rubric` 在主基座上已把统一判据顶到 1.000，
    通过率对"技能有没有被遵守"完全失去分辨力（天花板效应），拿通过率的零差值
    去断言"技能无效"是把测量失败当成结论。技能的价值先落在产出形态上——是否
    按"阶段—目标—关键机制—验收口径"逐段给全、是否给出可量化验收。这里用离线
    正则统计形态，和通过率并列汇报。
    """
    text = str(plan or "")
    stages = re.findall(
        r"(?:^|\n)#{0,6}\s*(?:阶段\s*[一二三四五六七八九十\d]+|第\s*\d+\s*阶段)",
        text,
    )
    checks = {
        # 技能要求"结构统一为阶段一/二/三…"：至少两段才算按契约分阶段
        "has_stage_structure": len(stages) >= 2,
        # 每阶段写清"目标"
        "stage_has_goal": bool(re.search(r"目标|交付物|完成后", text)),
        # 每阶段写清"关键机制"
        "stage_has_mechanism": bool(re.search(r"关键机制|机制|设计要点", text)),
        # 技能要求每阶段给"验收口径"：至少两处验收表述
        "acceptance_mentioned": len(re.findall(r"验收", text)) >= 2,
        # 技能要求"任何视情况而定都要换成条件与默认值"：量化密度作为代理
        "quantified": len(re.findall(r"\d", text)) >= 20,
    }
    return {
        "version": SKILL_ADHERENCE_VERSION,
        "contract": contract,
        "stages": len(stages),
        "acceptance_mentions": len(re.findall(r"验收", text)),
        "digits": len(re.findall(r"\d", text)),
        "checks": checks,
        "score": round(sum(1 for v in checks.values() if v) / len(checks), 4),
    }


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
    return f"{text[:head]}\n\n...[中间省略 {len(text) - limit} 字符，以下为方案结尾]...\n\n" f"{text[-tail:]}"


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
                    "true/false}}"
                ),
            },
            {
                "role": "user",
                "content": (f"需求：{topic}\n方案（全文 {len(plan)} 字符）：\n" f"{_prompt_text(plan)}\n请给出结论。"),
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
    role_models: dict[str, PlanCall] | None = None,
    judge_call: PlanCall | None = None,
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
    # 技能对齐消融：`IACP_SKILL_ONLY=writing-plans` 时只注入指定技能，
    # 其余口径（提示词尾部、判定器、轮次）完全不变，用来区分"技能有用"
    # 与"技能对口"——两者是不同命题，不能混在一个臂里。
    skill_only = tuple(x.strip() for x in os.environ.get("IACP_SKILL_ONLY", "").split(",") if x.strip()) or None
    record_dir = Path(record_dir)
    run_id = f"planning-{uuid.uuid4().hex[:8]}"
    arm_names = ["baseline", "extension"]
    if model_config is not None and autogen_available():
        arm_names = ["baseline", "direct", "extension"]
    if with_repair:
        arm_names.append("extension_repair")
    # 模型混合臂：规划者/审查者用不同模型（角色 → 模型的依据见 ROLE_TO_AGENT）
    if role_models:
        for mixed_arm in ("extension_mixed", "extension_mixed_skill"):
            if mixed_arm not in arm_names:
                arm_names.append(mixed_arm)
    # 显式指定对照臂（如只跑 extension/extension_repair 做自愈消融）
    if arms:
        arm_names = [
            a
            for a in arms
            if a
            in (
                "baseline",
                "baseline_rubric",
                "baseline_rubric_skill",
                "baseline_skill_only",
                "direct",
                "extension",
                "extension_repair",
                "extension_skill",
                "extension_mixed",
                "extension_mixed_skill",
            )
        ]
    arms = {name: {"passed": 0, "first_pass": 0, "calls": 0, "duration": 0.0, "failed": 0} for name in arm_names}
    # 混合臂缺角色模型时在开跑前就报错：否则每题都记成 failed，
    # 汇总里会变成"混合臂通过率 0%"这种看似有效的错误结论（静默降级）。
    if {"extension_mixed", "extension_mixed_skill"} & set(arm_names) and not role_models:
        raise RuntimeError("extension_mixed* 需要 role_models（运行器加 --model-mix）")

    for task in tasks:
        # 每题都必须覆盖：题目声明的风险维度 + 失败处理 + 可观测性。
        # 后两项是所有方案落地的最低要求（没有降级/兜底、没有指标与告警阈值
        # 的方案无法运维），单次调用最容易省略它们，编排的审查—修订会补上。
        required_dims = list(
            dict.fromkeys(list(task.get("quality_dimensions") or []) + ["failure_handling", "observability"])
        )
        for arm in arm_names:
            counter = _CountingModel(call_model)
            # 判定器可以与被测臂用不同模型（`--judge-model`）：换基座做实验时，
            # 若判定器跟着基座一起换，"裁判"就变了，跨轮次数字不可比。
            judge_counter = counter if judge_call is None else _CountingModel(judge_call)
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
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, judge_counter, required_dims)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                elif arm in ("baseline_rubric", "baseline_rubric_skill", "baseline_skill_only"):
                    # 消融：同提示词、单次调用（无审查回路）。rubric 两臂共用
                    # _rubric_arm_messages，只差一个技能块；skill_only 臂撤掉
                    # rubric，让技能成为唯一干预项（否则通过率天花板把技能差值压成 0）。
                    if arm == "baseline_skill_only":
                        base = await baseline_plan_with_skill_only(
                            task["topic"],
                            task["context"],
                            counter,
                            only=skill_only,
                        )
                        record["skill_block_chars"] = base.get("skill_block_chars") or 0
                        record["skills"] = base.get("skills") or {}
                    elif arm == "baseline_rubric_skill":
                        base = await baseline_plan_with_rubric_skill(
                            task["topic"],
                            task["context"],
                            counter,
                            required_dims,
                            only=skill_only,
                        )
                        record["skill_block_chars"] = base.get("skill_block_chars") or 0
                        record["skills"] = base.get("skills") or {}
                    else:
                        base = await baseline_plan_with_rubric(
                            task["topic"],
                            task["context"],
                            counter,
                            required_dims,
                        )
                    plan_text = base["plan"]
                    record["backend"] = base["backend"]
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, judge_counter, required_dims)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                elif arm == "direct":
                    direct = await baseline_autogen_direct(task["topic"], task["context"], model_config)
                    plan_text = direct["plan"]
                    record["backend"] = direct["backend"]
                    # 框架内部调用不经过 counter，按实际消息数补记，成本口径一致
                    counter.calls += int(direct.get("model_calls") or 1)
                    record["usage_framework"] = direct.get("usage") or {}
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, judge_counter, required_dims)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                else:
                    # 回路臂共 5 个：extension / extension_repair /
                    # extension_skill / extension_mixed / extension_mixed_skill。
                    # 差异只有两个维度——是否注入技能块、规划者与审查者是否换模型；
                    # 提示词构造与审查—修订流程完全同源，增量才可归因。
                    use_skills = arm in ("extension_skill", "extension_mixed_skill")
                    use_mixed = arm in ("extension_mixed", "extension_mixed_skill")
                    skill_block = ""
                    if use_skills:
                        skill_block, skill_meta = build_skill_block(task["topic"], only=skill_only)
                        record["skill_block_chars"] = len(skill_block)
                        record["skills"] = skill_meta
                    role_counters: dict[str, _CountingModel] = {}
                    role_router = None
                    if use_mixed:
                        roles = dict(role_models or {})
                        if not roles:
                            raise RuntimeError("extension_mixed* 需要 role_models（运行器加 --model-mix）")
                        role_counters = {r: _CountingModel(fn) for r, fn in roles.items()}
                        label_map = {"任务规划者": "planner", "审查者": "reviewer"}

                        def _role_dispatch(role_label, _c=role_counters, _m=label_map):
                            role = _m.get(role_label, "planner")
                            return _c.get(role) or _c["planner"]

                        role_router = _role_dispatch
                        record["role_models"] = {r: call_model_label(fn) for r, fn in roles.items()}
                    ext = await plan_with_review(
                        task["topic"],
                        task["context"],
                        role_counters.get("planner") or counter,
                        max_rounds=rounds_limit,
                        model_config=model_config,
                        required_dimensions=required_dims,
                        role_router=role_router,
                        skill_block=skill_block,
                    )
                    plan_text = ext["plan"]
                    record["backend"] = ext["backend"]
                    record["rounds"] = ext["rounds"]
                    record["accepted_internal"] = ext["accepted"]
                    record["degraded"] = ext.get("degraded") or ""
                    record["transcript"] = ext.get("transcript") or []
                    if role_counters:
                        # 混合臂的调用分散在各角色计数器里：成本按总和记，
                        # 同时把按角色拆分留在记录里（谁花了多少可复算）
                        record["role_usage"] = {r: c.usage for r, c in role_counters.items()}
                        counter.calls += sum(c.calls for c in role_counters.values())
                        counter.prompt_chars += sum(c.prompt_chars for c in role_counters.values())
                        counter.completion_chars += sum(c.completion_chars for c in role_counters.values())
                        # 判定器仍用统一审查者（与其它臂同源），否则通过率差异里
                        # 会混进"换了裁判"这个混淆项；这里必须标 judge_counter，
                        # 写成 counter 会把"生成用的模型"记成裁判，元数据就假了
                        record["judge_model"] = call_model_label(judge_counter)
                    # AutoGen 群聊走自己的客户端，不经过 counter；按实际消息数
                    # 补记，否则 extension 的成本会只剩评审那一次调用，和
                    # direct/baseline 不可比（会把编排算得异常便宜）。
                    if ext.get("backend") == "autogen-agentchat":
                        counter.calls += int(ext.get("model_calls") or 0)
                    record["usage_framework"] = ext.get("usage") or {}
                    verdict = await judge_plan_acceptance(task["topic"], plan_text, judge_counter, required_dims)
                    accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
                    record["review"] = verdict["review"]
                    if arm in (
                        "extension",
                        "extension_skill",
                        "extension_mixed",
                        "extension_mixed_skill",
                    ):
                        record["first_pass"] = bool(ext["accepted"] and ext["rounds"] <= 1)
                        if record["first_pass"]:
                            arms[arm]["first_pass"] += 1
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
                                task["topic"], plan_text, judge_counter, required_dims
                            )
                            accepted = bool(verdict["accepted"]) and judge_plan_structure(plan_text)["passed"]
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
            # 技能依从度与通过率并列落盘：通过率饱和时，形态差异只能从这里看
            record["skill_adherence"] = judge_skill_adherence(plan_text)
            record["plan"] = plan_text
            if judge_counter is not counter:
                # 判定器换模型时，它的开销仍计入本题总成本（否则"换裁判"会显得免费），
                # 但单独留一份 judge_usage，便于把生成与判定分开核算。
                counter.calls += judge_counter.calls
                counter.prompt_chars += judge_counter.prompt_chars
                counter.completion_chars += judge_counter.completion_chars
                record["judge_usage"] = judge_counter.usage
            record.setdefault("judge_model", call_model_label(judge_counter))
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
    arms = {
        "baseline": {"passed": 0, "calls": 0, "duration": 0.0, "failed": 0},
        "extension": {"passed": 0, "calls": 0, "duration": 0.0, "failed": 0},
    }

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
    # first_pass 已在记录中逐任务写入；汇总里补算（对所有回路臂一视同仁）
    loop_arms = (
        "extension",
        "extension_skill",
        "extension_mixed",
        "extension_mixed_skill",
    )
    if kind == "planning":
        for loop_arm in loop_arms:
            if loop_arm not in arms:
                continue
            files = sorted(record_dir.glob(f"{run_id}-*-{loop_arm}.json"))
            fp = 0
            role_models: dict = {}
            judge_model = ""
            for p in files:
                try:
                    rec = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if rec.get("first_pass"):
                    fp += 1
                role_models = rec.get("role_models") or role_models
                judge_model = rec.get("judge_model") or judge_model
            summary["arms"][loop_arm]["first_pass_rate"] = round(fp / n, 4) if files else None
            if loop_arm in ("extension_mixed", "extension_mixed_skill"):
                summary.setdefault("model_mix", {})[loop_arm] = {
                    "role_models": role_models,
                    "judge_model": judge_model,
                    "basis": str(assignment_path()),
                }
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
    if kind == "planning" and {"baseline_rubric", "baseline_rubric_skill"} <= set(arms):
        summary["skill_ablation"] = _skill_ablation(record_dir, run_id, n, arms)
    return summary


def _skill_ablation(record_dir: Path, run_id: str, n: int, arms: dict) -> dict:
    """技能增量：`baseline_rubric_skill` 减去 `baseline_rubric` 的配对结果。

    两臂在同一题目、同一提示词（只差技能块）上各跑一次，属于同一批样本的
    配对比较，因此用 McNemar 精确检验而不是两独立比例检验；逐题配对读原始
    记录，避免"汇总数字看起来变了、其实样本没对齐"。
    """
    from app.core.experiment_stats import mcnemar_exact, wilson_interval

    rubric_only = skill_better = paired = 0
    adherence: dict[str, list[float]] = {"baseline_rubric": [], "baseline_rubric_skill": []}
    adherence_stricter_first = adherence_stricter_second = 0
    for path in sorted(record_dir.glob(f"{run_id}-*-baseline_rubric.json")):
        task_id = path.name[len(run_id) + 1 : -len("-baseline_rubric.json")]
        other = record_dir / f"{run_id}-{task_id}-baseline_rubric_skill.json"
        if not other.exists():
            continue
        try:
            rec_without = json.loads(path.read_text(encoding="utf-8"))
            rec_with = json.loads(other.read_text(encoding="utf-8"))
            without = bool(rec_without.get("accepted"))
            with_skill = bool(rec_with.get("accepted"))
        except Exception:
            continue
        paired += 1
        if without and not with_skill:
            rubric_only += 1
        elif with_skill and not without:
            skill_better += 1
        # 依从度按记录里的离线分复算；老记录缺该字段时现算，保证跨批次可比
        score_without = (rec_without.get("skill_adherence") or judge_skill_adherence(rec_without.get("plan", "")))[
            "score"
        ]
        score_with = (rec_with.get("skill_adherence") or judge_skill_adherence(rec_with.get("plan", "")))["score"]
        adherence["baseline_rubric"].append(float(score_without))
        adherence["baseline_rubric_skill"].append(float(score_with))
        if score_without > score_with:
            adherence_stricter_first += 1
        elif score_with > score_without:
            adherence_stricter_second += 1

    rubric = arms["baseline_rubric"]
    skill = arms["baseline_rubric_skill"]
    mean_without = sum(adherence["baseline_rubric"]) / len(adherence["baseline_rubric"]) if paired else 0.0
    mean_with = sum(adherence["baseline_rubric_skill"]) / len(adherence["baseline_rubric_skill"]) if paired else 0.0
    return {
        "paired_runs": paired,
        "pass_rate_rubric_only": round(rubric["passed"] / n, 4),
        "pass_rate_with_skill": round(skill["passed"] / n, 4),
        "delta_pass_rate": round((skill["passed"] - rubric["passed"]) / n, 4),
        "rubric_ci95": [round(v, 4) for v in wilson_interval(rubric["passed"], n)],
        "skill_ci95": [round(v, 4) for v in wilson_interval(skill["passed"], n)],
        "discordant_rubric_only": rubric_only,
        "discordant_skill_only": skill_better,
        "mcnemar_p": round(mcnemar_exact(rubric_only, skill_better), 6),
        # 技能层第二口径：通过率饱和时，依从度才是能分辨"技能有没有被遵守"的量
        "adherence_rubric_only": round(mean_without, 4),
        "adherence_with_skill": round(mean_with, 4),
        "adherence_delta": round(mean_with - mean_without, 4),
        "adherence_discordant_rubric_only": adherence_stricter_first,
        "adherence_discordant_skill_only": adherence_stricter_second,
        "adherence_mcnemar_p": round(mcnemar_exact(adherence_stricter_first, adherence_stricter_second), 6),
        "cost_per_accepted_rubric_only": (round(rubric["calls"] / rubric["passed"], 3) if rubric["passed"] else None),
        "cost_per_accepted_with_skill": (round(skill["calls"] / skill["passed"], 3) if skill["passed"] else None),
        "note": (
            "只回答技能注入的净增量：两臂提示词同源、单次调用、无审查回路。"
            "通过率 mcnemar_p>0.05 且依从度也没差别时，正确结论是“该技能在这批"
            "任务上没有增量信息”；若通过率饱和（rubric 已 1.000）而依从度有差异，"
            "则结论是“技能改变了产出形态，但被规范层覆盖的判据看不出来”。"
        ),
    }
