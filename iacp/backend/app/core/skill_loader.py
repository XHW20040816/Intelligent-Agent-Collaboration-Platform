"""
技能加载器 — 从数据库加载已启用的技能，按智能体类型过滤后注入 system prompt。
确保 skill 配置真正在运行时起到 prompt 的作用。
"""

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.skill import SkillConfig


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


def _resolve_agent_types(skill: SkillConfig) -> list[str] | None:
    """返回技能适用的 agent_type 列表；None 表示通用技能。

    数据库 config.agent_types 优先于内置默认映射，便于运行时调整。
    """
    config = skill.config or {}
    if "agent_types" in config:
        configured = config.get("agent_types")
        return configured if configured else None
    return DEFAULT_AGENT_TYPES.get(skill.name)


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
        selected.append({"name": s.name, "content": s.content})
    return selected


def build_skills_prompt(skills: list[dict]) -> str:
    """将技能列表拼装为 system prompt 前缀。

    每个 skill 的 content 即为完整的提示词（如 SKILL.md 的 body 部分），
    直接作为 system prompt 的一部分注入到 LLM 调用中。
    """
    if not skills:
        return ""

    parts = ["## 可用技能 (Skills)\n"]
    for s in skills:
        parts.append(f"### {s['name']}\n{s['content']}\n")
    return "\n".join(parts)


async def get_skills_system_prompt(
    db: AsyncSession,
    agent_type: str | None = None,
) -> str:
    """便捷方法：加载已启用技能（可按 agent_type 过滤）并返回 system prompt 片段。"""
    skills = await load_enabled_skills(db, agent_type=agent_type)
    return build_skills_prompt(skills)
