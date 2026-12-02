"""第十三轮：技能改由「需求里的触发词」显式调用。

原先是按关键词猜用户想要哪个技能（SKILL_KEYWORDS + 中文 bigram 打分），
问题是打分不可解释、自定义技能没配词就永远选不中，还会把无关技能塞进预算
（实测"写登录页"选中过 banner-design）。改为：需求里写 `@技能名` 才注入，
没写就只注入该角色的核心技能。

这里覆盖：触发词解析、去触发词后的任务文本、注入选择、真实技能库行为、
以及 API/路由层面的可用性。
"""
import inspect
import sys

sys.path.insert(0, ".")

from app.core.skill_loader import (  # noqa: E402
    CORE_SKILLS,
    SKILLS_PROMPT_MAX_CHARS,
    build_skills_prompt,
    extract_trigger_tokens,
    resolve_triggers,
    strip_skill_triggers,
)


def _skills():
    return [
        {"name": "ui-ux-pro-max", "content": "# UI\n界面规范", "display_name": "UI 设计"},
        {"name": "karpathy-guidelines", "content": "# 规范\n简洁优先", "display_name": "编码规范"},
        {"name": "test-driven-development", "content": "# TDD\n先写测试", "display_name": "测试驱动"},
        {"name": "ckm:design", "content": "# 设计\n视觉", "aliases": ["visual-design"]},
        {"name": "unused-manual", "content": "# 手册\n很长的手册" * 50},
    ]


# ─── 1. 触发词语法 ──────────────────────────────────────────────────

def test_extract_at_and_hash_triggers():
    tokens = extract_trigger_tokens("@ui-ux-pro-max 帮我做个登录页 #test-driven-development")
    assert tokens == ["ui-ux-pro-max", "test-driven-development"]


def test_extract_is_case_insensitive_and_deduped():
    tokens = extract_trigger_tokens("@UI-UX-Pro-Max 再做一遍 @ui-ux-pro-max")
    assert tokens == ["UI-UX-Pro-Max"]


def test_extract_keeps_colon_names():
    """技能名里可能有冒号（如 ckm:design），不能被截断成 ckm。"""
    assert extract_trigger_tokens("用 @ckm:design 画个海报") == ["ckm:design"]


def test_email_is_not_treated_as_trigger():
    """x@example.com 里的 @ 前是字母，不是触发词——否则会把邮箱当技能名。"""
    assert extract_trigger_tokens("登录邮箱 x@example.com，做个页面") == []


def test_strip_triggers_leaves_clean_task_text():
    text = "@ui-ux-pro-max 做一个 Vue3 登录页，联系 x@example.com"
    cleaned = strip_skill_triggers(text)
    assert "@ui-ux-pro-max" not in cleaned
    assert "Vue3 登录页" in cleaned
    assert "x@example.com" in cleaned  # 邮箱必须原样保留


def test_strip_triggers_keeps_multiline_structure():
    cleaned = strip_skill_triggers("@test-driven-development\n写单元测试\n覆盖异常分支")
    assert cleaned.splitlines() == ["写单元测试", "覆盖异常分支"]


# ─── 2. 触发词 → 技能名 ─────────────────────────────────────────────

def test_resolve_matches_name_and_reports_unknown():
    matched, unknown = resolve_triggers("@ui-ux-pro-max @no-such-skill 做个页面", _skills())
    assert matched == ["ui-ux-pro-max"]
    assert unknown == ["no-such-skill"]


def test_resolve_supports_config_aliases():
    matched, unknown = resolve_triggers("@visual-design 画个海报", _skills())
    assert matched == ["ckm:design"]
    assert unknown == []


def test_resolve_preserves_user_order():
    matched, _ = resolve_triggers(
        "@test-driven-development @ui-ux-pro-max", _skills()
    )
    assert matched == ["test-driven-development", "ui-ux-pro-max"]


# ─── 3. 注入选择 ───────────────────────────────────────────────────

def test_without_trigger_only_core_skills_are_injected():
    """没写触发词时不能"猜"，只注入角色核心技能。"""
    prompt = build_skills_prompt(
        _skills(), query="帮我写一个 Vue3 登录页，带表单校验",
        priority=CORE_SKILLS["code_agent"],
    )
    assert "### karpathy-guidelines" in prompt
    # 关键词里满是"登录页""界面"，但不写 @ 就不该注入
    assert "### ui-ux-pro-max" not in prompt
    assert "### unused-manual" not in prompt


def test_triggered_skill_is_injected_first():
    prompt = build_skills_prompt(
        _skills(), query="@ui-ux-pro-max 做个登录页",
        priority=CORE_SKILLS["code_agent"],
    )
    body = prompt.split("### ")
    assert body[1].startswith("ui-ux-pro-max"), body[1][:40]
    assert "### karpathy-guidelines" in prompt


def test_prompt_reports_unknown_trigger():
    prompt = build_skills_prompt(_skills(), query="@no-such-skill 做点事", priority=())
    assert "未识别" in prompt
    assert "@no-such-skill" in prompt


def test_prompt_lists_trigger_index():
    """末尾要给出可用技能清单，用户才知道还能点名哪些技能。"""
    prompt = build_skills_prompt(_skills(), query="@ckm:design 画海报")
    assert "触发词索引" in prompt
    assert "@unused-manual" in prompt  # 未注入正文，但出现在索引里


def test_trigger_survives_tight_budget():
    """预算紧张时触发器点名的技能不能被核心技能挤掉。"""
    skills = [
        {"name": "big-core", "content": "c" * 3000},
        {"name": "wanted", "content": "w" * 3000},
    ]
    prompt = build_skills_prompt(
        skills, query="@wanted 做事", max_chars=4000, priority=("big-core",)
    )
    assert "### wanted" in prompt


# ─── 4. 真实技能库 ─────────────────────────────────────────────────

def _real_skills(agent_type: str) -> list[dict]:
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.config import settings
    from app.core.skill_loader import load_enabled_skills

    async def run():
        engine = create_async_engine(settings.database_url, poolclass=NullPool)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as db:
                return await load_enabled_skills(db, agent_type=agent_type)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_real_skill_library_trigger_works():
    skills = _real_skills("code_agent")
    assert skills, "技能库为空，测试前提不成立"
    assert any(s["name"] == "ui-ux-pro-max" for s in skills)

    prompt = build_skills_prompt(
        skills, query="@ui-ux-pro-max 写一个 Vue3 登录页",
        priority=CORE_SKILLS["code_agent"],
    )
    assert "### ui-ux-pro-max" in prompt
    # 显式点名的技能 + 核心技能，体积远小于整库
    assert len(prompt) <= SKILLS_PROMPT_MAX_CHARS + 500


def test_real_skill_library_without_trigger_is_small():
    skills = _real_skills("code_agent")
    prompt = build_skills_prompt(
        skills, query="写一个 Vue3 登录页并做表单校验", priority=CORE_SKILLS["code_agent"]
    )
    # 只剩核心技能，几千字符量级，而不是之前的 13 万
    assert len(prompt) < 12000, f"实际 {len(prompt)}"
    assert "### karpathy-guidelines" in prompt


# ─── 5. 触发词不污染任务文本 ────────────────────────────────────────

def test_intent_parser_strips_triggers_before_llm():
    """触发词是指令，不能进 LLM 的需求文本，否则会被抄进子任务描述。"""
    from app.core import intent_parser

    src = inspect.getsource(intent_parser.parse_intent)
    assert "strip_skill_triggers(user_input)" in src
    # 技能选择仍然要用原文（含触发词）
    assert "query=user_input" in src


def test_intents_response_exposes_triggers():
    from app.api.v1.intents import _to_response
    from app.models.intent import Intent

    intent = Intent(
        id="i1",
        user_input="@ui-ux-pro-max 做个登录页 @ui-ux-pro-max",
        parsed={"subtasks": []},
        status="done",
    )
    payload = _to_response(intent)
    assert payload["skill_triggers"] == ["@ui-ux-pro-max"]


# ─── 6. 前端可用性 ─────────────────────────────────────────────────

def test_trigger_endpoint_is_not_shadowed_by_id_route():
    """`/skills/triggers` 必须排在 `/skills/{skill_id}` 之前，否则会被当成 ID。"""
    from app.api.v1 import skills as skills_api

    paths = [route.path for route in skills_api.router.routes]
    assert "/skills/triggers" in paths
    assert paths.index("/skills/triggers") < paths.index("/skills/{skill_id}")
