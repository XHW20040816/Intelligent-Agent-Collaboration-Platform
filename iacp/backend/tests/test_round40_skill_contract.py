# -*- coding: utf-8 -*-
"""轮次 40：技能层的交付契约守卫与依从度评分。

背景（来自实测归因，不是设计想象）：
- planning-v5-ladder-qwen：plan_agent 的核心技能是 brainstorming / writing-plans，
  注入后 ``baseline_rubric_skill`` 通过率 0/30（``baseline_rubric`` 为 30/30）。
  原因是这两个技能要求"未获批准不得给方案""一次只问一个问题""交付后反问
  Which approach?"，与"一次性直接交付方案"的契约正相反。
- planning-v8-flash：核心技能换成 plan-writing 后不再有害，但通过率已饱和，
  技能层的价值在通过率上恒为 0——需要另一个口径（依从度）才可测。

本文件锁住三件事：核心技能必须与交付契约同向、冲突技能不得展开正文、
依从度评分能区分"按契约写"与"没按契约写"。
"""

from __future__ import annotations

import pytest

from app.core.skill_loader import (
    CORE_SKILLS,
    build_skills_prompt,
    skill_contract_conflicts,
)

INTERACTIVE_SKILL = (
    "# Brainstorming\n"
    "<HARD-GATE>\n"
    "Do NOT write any code or take any implementation action until you have presented\n"
    "a design and the user has approved it.\n"
    "</HARD-GATE>\n"
    "Ask clarifying questions one at a time.\n"
)

DELIVERY_SKILL = "# 分阶段方案\n每阶段写目标、关键机制与验收口径，不要反问澄清。\n"


def _skill(name: str, content: str) -> dict:
    return {"name": name, "content": content, "display_name": name, "aliases": []}


def test_plan_agent_core_skills_are_delivery_oriented():
    """plan_agent 的核心技能必须是同向的交付契约技能。"""
    assert CORE_SKILLS["plan_agent"] == ["plan-writing"], (
        "plan_agent 的核心技能不能是 brainstorming / writing-plans：它们要求先获批、"
        "逐个反问，注入后实测把规划通过率从 1.000 打到 0.000"
    )
    assert "brainstorming" not in CORE_SKILLS["plan_agent"]
    assert "writing-plans" not in CORE_SKILLS["plan_agent"]


def test_skill_contract_conflicts_detects_hard_gate_and_interrogation():
    reasons = skill_contract_conflicts(INTERACTIVE_SKILL)
    assert reasons, "HARD-GATE + 逐个反问必须被识别为契约冲突"
    assert any("硬闸门" in r for r in reasons)
    assert any("交互式澄清" in r for r in reasons)
    assert skill_contract_conflicts(DELIVERY_SKILL) == [], "同向的交付契约技能不应误报"


def test_conflicting_core_skill_is_not_expanded():
    """核心技能若与一次性交付冲突，只留在索引里，不展开正文。"""
    skills = [_skill("brainstorming", INTERACTIVE_SKILL), _skill("plan-writing", DELIVERY_SKILL)]
    out = build_skills_prompt(skills, query="设计哈希短链服务", priority=["brainstorming", "plan-writing"])
    assert "HARD-GATE" not in out, "冲突技能的正文不能进 system prompt"
    assert "验收口径" in out, "同向技能仍须正常展开"
    assert "契约冲突" in out, "降级原因必须写进提示词与日志，不能静默丢弃"
    assert "@brainstorming" in out, "降级后仍要能在触发词索引里被点名"


def test_explicit_trigger_respects_user_intent():
    """用户显式 @ 点名时尊重用户意图：交互式技能照常注入。"""
    skills = [_skill("brainstorming", INTERACTIVE_SKILL), _skill("plan-writing", DELIVERY_SKILL)]
    out = build_skills_prompt(skills, query="@brainstorming 帮我梳理需求", priority=["plan-writing"])
    assert "HARD-GATE" in out


def test_guard_can_be_disabled_for_ablation():
    """消融实验需要"原样注入"时能关掉守卫，保证实验口径可控。"""
    skills = [_skill("brainstorming", INTERACTIVE_SKILL)]
    out = build_skills_prompt(
        skills, query="", priority=["brainstorming"], enforce_contract=False
    )
    assert "HARD-GATE" in out


def test_judge_skill_adherence_separates_contract_compliance():
    from harness.planning import judge_skill_adherence

    compliant = (
        "## 阶段一：存储与一致性\n__目标__：完成写入基座\n__关键机制__：唯一约束 + 事务边界\n"
        "验收：压测 5 分钟，seq 无空洞\n"
        "## 阶段二：幂等与重试\n__目标__：重复投递不重复生效\n__关键机制__：幂等键 + 去重表\n"
        "验收：重复提交 1000 次只落 1 行，P99 < 150ms\n"
    )
    sloppy = "阶段一 先做数据库。阶段二 再做缓存。阶段三 上线。"

    good = judge_skill_adherence(compliant)
    bad = judge_skill_adherence(sloppy)
    assert good["score"] > bad["score"], "按契约写出的方案依从度必须更高"
    assert good["checks"]["acceptance_mentioned"] is True
    assert bad["checks"]["acceptance_mentioned"] is False
    assert 0.0 <= bad["score"] <= 1.0 and 0.0 <= good["score"] <= 1.0


@pytest.mark.parametrize("empty", ["", None])
def test_judge_skill_adherence_tolerates_empty(empty):
    from harness.planning import judge_skill_adherence

    result = judge_skill_adherence(empty)
    assert result["score"] == 0.0
    assert result["stages"] == 0

