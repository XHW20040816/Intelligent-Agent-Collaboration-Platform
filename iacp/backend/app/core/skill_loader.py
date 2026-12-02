"""
技能加载器 — 从数据库加载已启用的技能，按智能体类型过滤后注入 system prompt。

技能调用方式：**显式触发词**。用户在需求文本里写 `@技能名`（也接受 `#技能名`），
该技能就会被注入到这条需求拆出的所有子任务的 prompt 中。没写触发词时只注入
该角色的核心技能（CORE_SKILLS），不再靠关键词猜用户想要什么。

为什么不做关键词猜测：技能正文里"包含""可以""一个"这类通用词到处都是，
按词频/共现打分会让无关技能排到前面（实测"写登录页"曾命中 banner-design）。
让用户显式点名，行为可预期、可解释，答辩时也说得清"这条技能为什么被注入"。

预算仍然必须遵守：技能库是人工沉淀的长文档（单个 skill 上万字符），全量拼接
会让每次子任务调用背上十几万字符。因此单条技能截断到 SKILL_CONTENT_MAX_CHARS，
总量控制在 SKILLS_PROMPT_MAX_CHARS，超出的技能只列名字。
"""

import os
import re

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.skill import SkillConfig


# 注入预算（字符数）。默认 12000 字符 ≈ 6k tokens，给任务描述、上游产物、
# 输出留足空间；可通过环境变量调整，设 0 表示不限制。
SKILLS_PROMPT_MAX_CHARS = int(os.environ.get("SKILLS_PROMPT_MAX_CHARS", "12000"))
# 单个技能最多注入的字符数，避免一个超大技能吃掉全部预算
SKILL_CONTENT_MAX_CHARS = int(os.environ.get("SKILL_CONTENT_MAX_CHARS", "3000"))
# 末尾"触发词索引"（可用技能清单）的长度上限，防止索引本身挤占正文预算
SKILL_INDEX_MAX_CHARS = int(os.environ.get("SKILL_INDEX_MAX_CHARS", "600"))


# 触发词语法：@技能名 / #技能名（兼容全角＠＃）。
# 前置断言排除邮箱：`user@example.com` 里 @ 前面是字母，不会被当成触发词。
TRIGGER_RE = re.compile(r"(?<![0-9A-Za-z_])[@＠＃#]([0-9A-Za-z_\-.:]+)")


# 技能 → 适用智能体的默认映射（可被数据库 config.agent_types 覆盖）
# 未出现在此表中的技能视为通用技能，注入所有智能体
DEFAULT_AGENT_TYPES: dict[str, list[str]] = {
    # 规划与协作
    "brainstorming": ["plan_agent", "code_agent"],
    "writing-plans": ["plan_agent"],
    "dispatching-parallel-agents": ["plan_agent"],
    "using-superpowers": ["plan_agent"],
    # 编码
    "executing-plans": ["code_agent"],
    "subagent-driven-development": ["code_agent"],
    "using-git-worktrees": ["code_agent"],
    "finishing-a-development-branch": ["code_agent", "review_agent"],
    "receiving-code-review": ["code_agent"],
    "requesting-code-review": ["code_agent", "review_agent"],
    "karpathy-guidelines": ["code_agent", "review_agent"],
    # 测试与质量
    "test-driven-development": ["code_agent", "test_agent"],
    "systematic-debugging": ["code_agent", "test_agent"],
    "verification-before-completion": ["test_agent", "review_agent"],
    # 设计与前端
    "ui-ux-pro-max": ["code_agent"],
    "ckm:design": ["code_agent"],
    "ckm:design-system": ["code_agent"],
    "ckm:ui-styling": ["code_agent"],
    "ckm:brand": ["code_agent"],
    "ckm:banner-design": ["code_agent"],
    # 文档与内容
    "chinese-thesis-workbench": ["doc_agent"],
    "ckm:slides": ["doc_agent"],
    "pptxgenjs": ["doc_agent"],
    "writing-skills": ["doc_agent"],
}


# 每个智能体的"核心技能"：不论需求里写没写触发词都注入（按此顺序），
# 因为它们是该角色的通用行为约束（如编码规范、测试先行）。
CORE_SKILLS: dict[str, list[str]] = {
    "plan_agent": ["brainstorming", "writing-plans"],
    "code_agent": ["karpathy-guidelines"],
    "test_agent": ["test-driven-development", "verification-before-completion"],
    "review_agent": ["requesting-code-review"],
    "doc_agent": ["chinese-thesis-workbench"],
}


# ─── 触发词解析 ─────────────────────────────────────────────────────


def extract_trigger_tokens(text: str) -> list[str]:
    """提取文本里出现的 `@技能名` 触发词（按出现顺序去重，保留原写法）。

    只做语法提取，不校验技能是否存在——调用方（前端展示、日志）无需查库。
    """
    if not text:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for match in TRIGGER_RE.finditer(text):
        token = match.group(1).strip(".:-_ ")
        if not token:
            continue
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        tokens.append(token)
    return tokens


def strip_skill_triggers(text: str) -> str:
    """去掉触发词，得到"纯任务描述"。

    触发词是给调度层看的指令，不该污染送进 LLM 的需求文本——否则模型会把
    `@ui-ux-pro-max` 当成任务内容写进子任务描述里。
    """
    if not text:
        return ""
    cleaned = TRIGGER_RE.sub(" ", text)
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _skill_aliases(skill: dict) -> set[str]:
    """技能可被触发的名字：技能名、展示名、config.triggers 里的别名。"""
    names = {str(skill.get("name") or "").strip().lower()}
    display = str(skill.get("display_name") or "").strip().lower()
    if display:
        names.add(display)
    for alias in skill.get("aliases") or []:
        alias = str(alias).strip().lower()
        if alias:
            names.add(alias)
    names.discard("")
    return names


def resolve_triggers(text: str, skills: list[dict]) -> tuple[list[str], list[str]]:
    """把需求里的触发词解析为技能名。

    返回 (命中技能名列表, 未识别的触发词)。别名冲突时按技能名排序先到先得。
    """
    tokens = extract_trigger_tokens(text)
    if not tokens:
        return [], []

    lookup: dict[str, str] = {}
    for skill in skills:
        for alias in _skill_aliases(skill):
            lookup.setdefault(alias, skill["name"])

    matched: list[str] = []
    unknown: list[str] = []
    for token in tokens:
        name = lookup.get(token.lower())
        if name is None:
            unknown.append(token)
            continue
        if name not in matched:
            matched.append(name)
    return matched, unknown


# ─── 加载与拼装 ─────────────────────────────────────────────────────


def _resolve_agent_types(skill: SkillConfig) -> list[str] | None:
    """返回技能适用的 agent_type 列表；None 表示通用技能。

    数据库 config.agent_types 优先于内置默认映射，便于运行时调整。
    """
    config = skill.config or {}
    if not isinstance(config, dict) or "agent_types" not in config:
        return DEFAULT_AGENT_TYPES.get(skill.name)
    configured = config.get("agent_types")
    # 容错：数据库里可能存成字符串（"code_agent"）而非列表。
    # 若不归一化，"agent" in "code_agent" 会变成子串匹配，导致技能误注入。
    if isinstance(configured, str):
        configured = [configured] if configured.strip() else None
    elif isinstance(configured, (list, tuple, set)):
        configured = list(configured)
    else:
        configured = None
    return configured if configured else None


def _resolve_aliases(skill: SkillConfig) -> list[str]:
    """从 config.triggers / config.aliases 读取技能别名。"""
    config = skill.config or {}
    if not isinstance(config, dict):
        return []
    raw = config.get("triggers")
    if raw is None:
        raw = config.get("aliases")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


async def load_enabled_skills(
    db: AsyncSession,
    agent_type: str | None = None,
) -> list[dict]:
    """加载已启用技能，可按 agent_type 过滤。

    - agent_type=None：返回全部启用技能
    - 技能配置了 agent_types 且不含目标类型时跳过
    - 未配置 agent_types 的技能视为通用技能，始终返回
    """
    result = await db.execute(
        select(SkillConfig).where(SkillConfig.enabled == True).order_by(SkillConfig.name)
    )
    skills = result.scalars().all()

    selected: list[dict] = []
    for s in skills:
        if not s.content or not s.content.strip():
            continue
        if agent_type:
            allowed = _resolve_agent_types(s)
            if allowed and agent_type not in allowed:
                continue
        selected.append(
            {
                "name": s.name,
                "content": s.content,
                "display_name": s.display_name or s.name,
                "aliases": _resolve_aliases(s),
            }
        )
    return selected


def _truncate(content: str, limit: int) -> str:
    if limit <= 0 or len(content) <= limit:
        return content
    return content[:limit] + "\n……（技能内容超出单条上限，已截断）"


def _trigger_index(skills: list[dict]) -> str:
    """可用技能的触发词清单（只有名字，不占正文预算）。"""
    text = "触发词索引：" + "、".join(f"@{s['name']}" for s in skills)
    if len(text) > SKILL_INDEX_MAX_CHARS:
        text = text[:SKILL_INDEX_MAX_CHARS] + "…"
    return text


def build_skills_prompt(
    skills: list[dict],
    query: str = "",
    max_chars: int | None = None,
    per_skill_max: int | None = None,
    priority: tuple[str, ...] | list[str] = (),
) -> str:
    """将技能列表拼装为 system prompt 前缀。

    注入内容 = 需求里 `@` 点名的技能 + priority（角色核心技能）。
    两者都为空时退回旧行为（按预算尽量全量注入），避免直接调用本函数时
    拿到一个只有标题的空 prompt。
    """
    if not skills:
        return ""

    budget = SKILLS_PROMPT_MAX_CHARS if max_chars is None else max_chars
    per_skill = SKILL_CONTENT_MAX_CHARS if per_skill_max is None else per_skill_max

    # 单条上限始终生效：即使总量不设限，也不允许一个超大技能独占上下文
    capped = [
        {
            "name": s["name"],
            "content": _truncate(s.get("content", ""), per_skill),
            "display_name": s.get("display_name") or s["name"],
            "aliases": s.get("aliases") or [],
        }
        for s in skills
    ]
    by_name = {s["name"]: s for s in capped}

    triggered, unknown = resolve_triggers(query, capped)
    core = [name for name in priority if name in by_name]

    ordered: list[str] = []
    for name in list(triggered) + core:
        if name in by_name and name not in ordered:
            ordered.append(name)

    full = "\n".join(
        ["## 可用技能 (Skills)\n"] + [f"### {s['name']}\n{s['content']}\n" for s in capped]
    )
    # 需求里写了触发词却一个都没命中时，同样按"显式调用"处理：不退回全量注入，
    # 否则用户拼错技能名会得到与预期完全相反的结果（整库全塞）。
    if not ordered and not unknown:
        # 既没显式触发词也没核心技能：保持旧行为，交给预算裁剪
        if budget <= 0 or len(full) <= budget:
            return full
        ordered = [s["name"] for s in capped]

    header_lines = [
        "## 可用技能 (Skills)",
        f"（技能库共 {len(skills)} 项。需求中用 @技能名 显式指定的技能、以及本角色"
        f"的核心技能会被注入；其余技能未展开，需要时在需求里写 @技能名）",
    ]
    if triggered:
        header_lines.append("需求显式指定：" + "、".join(f"@{n}" for n in triggered))
    if core:
        header_lines.append("角色核心技能：" + "、".join(f"@{n}" for n in core))
    if unknown:
        header_lines.append(
            "未识别或当前角色不适用：" + "、".join(f"@{u}" for u in unknown)
            + "（请从下方触发词索引中选择）"
        )
    header = "\n".join(header_lines) + "\n"

    parts: list[str] = [header]
    used = len(header)
    omitted: list[str] = []

    for name in ordered:
        skill = by_name[name]
        # 已按单条上限裁剪过，这里不能再截断（会把省略号又切一刀）
        block = f"### {name}\n{skill.get('content', '')}\n"
        # 至少要注入一个技能，否则 system prompt 里只剩标题
        if used + len(block) > budget and len(parts) > 1:
            omitted.append(name)
            continue
        parts.append(block)
        used += len(block)

    if omitted:
        tail = "未展开（超出预算）：" + "、".join(f"@{n}" for n in omitted)
        if used + len(tail) <= budget + 200:
            parts.append(tail)
            used += len(tail)

    # 索引放在最后：让模型知道还有哪些技能可以点名
    index = _trigger_index(capped)
    if index and used + len(index) <= budget + 200:
        parts.append(index)

    return "\n".join(parts)


def describe_skills(skills: list[dict]) -> list[dict]:
    """给前端用的触发词清单（技能名 + 别名），用于需求输入框的快捷插入。"""
    described: list[dict] = []
    for skill in skills:
        described.append(
            {
                "name": skill["name"],
                "trigger": f"@{skill['name']}",
                "display_name": skill.get("display_name") or skill["name"],
                "aliases": [f"@{a}" for a in skill.get("aliases") or []],
            }
        )
    return described


async def get_skills_system_prompt(
    db: AsyncSession,
    agent_type: str | None = None,
    query: str = "",
) -> str:
    """便捷方法：加载已启用技能（可按 agent_type 过滤）并返回 system prompt 片段。

    query 通常是需求原文——里面的 `@技能名` 就是本次要显式调用的技能。
    该角色的核心技能（CORE_SKILLS）始终注入。
    """
    skills = await load_enabled_skills(db, agent_type=agent_type)
    return build_skills_prompt(
        skills, query=query, priority=CORE_SKILLS.get(agent_type or "", ())
    )
