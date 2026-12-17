"""审查结论判定与 AutoGen 终止条件的回归测试。

背景：曾出现 "NOT APPROVED / 暂不 APPROVED" 被当成通过——终止条件用
TextMentionTermination 做子串匹配，审查者只要复述了 APPROVED 就算通过。
这会让规划实验的通过率虚高，也会让真实群聊在第一轮就终止。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.pro.extensions import _autogen_termination, _review_accepted


@pytest.mark.parametrize(
    "text,expected",
    [
        ("方案完整，APPROVED", True),
        ("审查结论：有条件通过（APPROVED）", True),
        ("**结论：NOT APPROVED（需修订后复审）**", False),
        ("暂不 APPROVED，需补充错误处理", False),
        ("审查结论：REVISE，暂不 APPROVED", False),
        ("不予通过", False),
        ("不批准直接实施", False),
        ("未通过：缺少回滚方案", False),
        ("方案整体可接受，无需修订，APPROVED", True),
        ("结论：通过", True),
        ("缺少关键设计，请补充后复审", False),
        # 正文的“暂不包含/暂不做”不是审查结论，不能覆盖结论行
        ("## 结论：APPROVED\n- 范围：MVP 与暂不包含项", True),
        ("评审结论：通过。暂不做项已明确冻结。", True),
        ("## 结论：暂不 APPROVED\n方案需补充回滚预案", False),
        # 真实审查者用过 CHANGES REQUESTED（括号里还提到 APPROVED）
        ("## 审查结论：CHANGES REQUESTED（不能输出 APPROVED）", False),
        ("## 审查结论\n\n**NOT APPROVED（需补充后复审）**\n补齐后可进入 APPROVED", False),
        # 结论行明确通过时，正文出现阻断项复述也不改变判定
        ("## 结论：APPROVED\n- 已关闭的阻断项：早期版本未定义余额扣减", True),
    ],
)
def test_review_accepted_negation_first(text: str, expected: bool):
    assert _review_accepted(text) is expected


def _msg(source: str, content: str):
    return SimpleNamespace(source=source, content=content)


@pytest.mark.asyncio
async def test_termination_only_on_affirmative_reviewer():
    # AutoGen 属于 Pro 可选依赖；基础 CI 只装 requirements.lock，没装就跳过。
    pytest.importorskip("autogen_agentchat")
    condition = _autogen_termination(rounds_limit=2)

    # 规划者自己说 APPROVED 不触发（来源过滤）
    assert await condition([_msg("iacp_planner", "APPROVED")]) is None
    # 审查者的否定结论不触发
    assert await condition([_msg("iacp_reviewer", "NOT APPROVED，需修订")]) is None
    # 审查者的肯定结论才触发
    stop = await condition([_msg("iacp_reviewer", "方案完整，APPROVED")])
    assert stop is not None
    assert condition.terminated is True

    await condition.reset()
    assert condition.terminated is False
