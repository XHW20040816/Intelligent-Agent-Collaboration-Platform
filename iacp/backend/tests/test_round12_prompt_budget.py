"""第十二轮：prompt 体积预算（技能注入 + 上游产物上下文）。

问题：技能库全量拼接，code_agent 单次调用要背 13.5 万字符（约 6.7 万 tokens）；
上游产物每条 2000 字符但总量不封顶。两者叠加会直接把 32k 上下文模型打爆，
大上下文模型也会把成本和延迟翻几倍，并且技能文本会随 IoA 信封落进消息表。
"""
import inspect
import sys

import pytest

sys.path.insert(0, ".")

from app.core.skill_loader import (  # noqa: E402
    SKILL_CONTENT_MAX_CHARS,
    SKILLS_PROMPT_MAX_CHARS,
    build_skills_prompt,
)


def _skills(n: int, size: int, prefix: str = "skill") -> list[dict]:
    return [
        {"name": f"{prefix}-{i}", "content": f"# {prefix}{i}\n" + ("x" * size)}
        for i in range(n)
    ]


# ─── 1. 技能注入预算 ────────────────────────────────────────────────

def test_small_skill_set_is_injected_verbatim():
    """小技能库保持原样，不引入截断或额外说明。"""
    skills = [{"name": "a", "content": "# A\ncontent a"}, {"name": "b", "content": "# B\ncontent b"}]
    prompt = build_skills_prompt(skills)
    assert prompt == "## 可用技能 (Skills)\n\n### a\n# A\ncontent a\n\n### b\n# B\ncontent b\n"


def test_oversized_skill_set_respects_budget():
    skills = _skills(20, 5000)
    prompt = build_skills_prompt(skills)
    assert len(prompt) <= SKILLS_PROMPT_MAX_CHARS + 300, f"实际 {len(prompt)}"
    assert "未展开" in prompt  # 超出预算的技能要明确告知模型


def test_single_skill_content_is_capped():
    skills = _skills(3, 20000)
    prompt = build_skills_prompt(skills, max_chars=0)  # 0 = 不限制总量
    # 总量不限制时仍要有单条上限，避免一个超大技能独占上下文
    for s in skills:
        assert s["content"][: SKILL_CONTENT_MAX_CHARS + 1] not in prompt


def test_relevant_skill_is_preferred():
    """需求里用 @ 点名的技能必须排在第一位注入。"""
    relevant = {
        "name": "ui-skill",
        "content": "# UI\n登录页 表单校验 错误提示\n" + "y" * 4000,
    }
    irrelevant = _skills(6, 4000, prefix="unrelated")
    prompt = build_skills_prompt(
        irrelevant + [relevant], query="@ui-skill 给登录页做表单校验与错误提示", max_chars=3000
    )
    first_block = prompt.split("### ")[1]
    assert first_block.startswith("ui-skill"), first_block[:40]


def test_zero_budget_means_unlimited():
    skills = _skills(4, 1000)
    prompt = build_skills_prompt(skills, max_chars=0)
    assert prompt.count("### ") == 4
    assert "未展开" not in prompt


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


@pytest.mark.parametrize(
    "query,expected",
    [
        ("@ui-ux-pro-max 写一个 Vue3 登录页，包含表单校验", "ui-ux-pro-max"),
        ("@test-driven-development 给用户服务写 pytest 单元测试", "test-driven-development"),
        ("@systematic-debugging 接口报错了，帮我排查这个 bug", "systematic-debugging"),
    ],
)
def test_trigger_routing_picks_expected_skill(query, expected):
    """需求里 @ 点名的技能必须被注入，否则"按触发词调用"就是空转。"""
    from app.core.skill_loader import CORE_SKILLS

    prompt = build_skills_prompt(
        _real_skills("code_agent"), query=query,
        priority=CORE_SKILLS.get("code_agent", ()),
    )
    assert f"### {expected}\n" in prompt
    assert len(prompt) <= SKILLS_PROMPT_MAX_CHARS + 500


def test_core_skill_always_included():
    from app.core.skill_loader import CORE_SKILLS

    prompt = build_skills_prompt(
        _real_skills("code_agent"), query="随便写点东西",
        priority=CORE_SKILLS.get("code_agent", ()),
    )
    assert "### karpathy-guidelines\n" in prompt


def test_real_code_agent_prompt_is_bounded():
    """回归守卫：真实技能库里 code_agent 的注入体积必须受控。

    用独立的 NullPool 引擎读库：全局 async_session 绑定在主事件循环上，
    在 asyncio.run() 里复用会把连接留在已关闭的 loop 里，污染后续测试。
    """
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
                skills = await load_enabled_skills(db, agent_type="code_agent")
        finally:
            await engine.dispose()
        return build_skills_prompt(
            skills, query="@ui-ux-pro-max 写一个 Vue3 登录页并做表单校验"
        )

    prompt = asyncio.run(run())
    assert prompt, "技能库为空，测试前提不成立"
    assert len(prompt) <= SKILLS_PROMPT_MAX_CHARS + 500, f"实际 {len(prompt)} 字符"


# ─── 2. 上游产物上下文预算 ──────────────────────────────────────────

def _dep(node_id: str, files: int, size: int):
    from app.models.task import SubTask

    return SubTask(
        id=node_id,
        task_id="t",
        node_id=node_id,
        description=f"节点 {node_id}",
        dependencies=[],
        output_data={"files": {f"f{i}.py": "z" * size for i in range(files)}},
    )


def test_context_respects_total_budget():
    from app.core.execution_engine import _build_context
    from app.models.task import SubTask

    deps = {f"n{i}": _dep(f"n{i}", files=8, size=1800) for i in range(3)}
    target = SubTask(
        id="cur", task_id="t", node_id="cur", description="当前节点",
        dependencies=list(deps), output_data=None,
    )
    ctx = _build_context(target, deps, max_chars=4000)
    assert len(ctx) <= 4000 + 200, f"实际 {len(ctx)}"
    assert "未注入" in ctx


def test_context_without_deps_is_empty_marker():
    from app.core.execution_engine import _build_context
    from app.models.task import SubTask

    target = SubTask(id="c", task_id="t", node_id="c", description="d",
                     dependencies=[], output_data=None)
    assert _build_context(target, {}) == "无"


# ─── 3. 消息落库不存整份技能 ────────────────────────────────────────

def test_request_message_log_omits_skill_text():
    from app.core import execution_engine

    src = inspect.getsource(execution_engine._execute_subtask)
    assert "log_envelope" in src
    assert "已省略" in src
    # 落库用的必须是裁剪后的副本，而不是原始 envelope
    assert "_record_message_sync(db, log_envelope)" in src
