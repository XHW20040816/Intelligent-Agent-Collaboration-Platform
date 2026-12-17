"""第三轮审查修复项的回归测试。

覆盖：
1. SKILL.md 畸形 YAML frontmatter 不再抛 AttributeError -> 500
2. parse_intent 顶层 confidence 兜底
3. release_lock 异常时如实返回 False
4. fail_stale_parsing_intents 被其它 worker 持锁时跳过
"""
import json

import pytest

from app.api.v1.skills import _parse_skill_md
from app.core import intent_parser, redis_client
from app.core.intent_parser import parse_intent
from app.core.llm_client import ApiFormat, ModelConfig
from app.services import intent_service

# ─── 1. SKILL.md 解析 ─────────────────────────────────────────────

class TestSkillMdParsing:
    @pytest.mark.parametrize("frontmatter", [
        "",                  # safe_load -> None
        "- a\n- b",          # list
        "just a string",     # str
        "123",               # int
        "name: 123",         # name 非字符串
        "name: [a, b]",      # name 是列表
        "config: [1, 2]",    # config 非 dict
        "enabled: 'yes'",    # enabled 非 bool
    ])
    def test_malformed_frontmatter_never_raises(self, frontmatter):
        parsed = _parse_skill_md(f"---\n{frontmatter}\n---\n\nbody text")
        assert isinstance(parsed, dict)
        assert isinstance(parsed["name"], str)
        assert isinstance(parsed["display_name"], str)
        assert isinstance(parsed["description"], str)
        assert isinstance(parsed["config"], dict)
        assert isinstance(parsed["enabled"], bool)
        assert parsed["content"] == "body text"

    def test_valid_frontmatter_kept(self):
        parsed = _parse_skill_md(
            "---\nname: code\ndisplay_name: Code Skill\ndescription: desc\n"
            "config:\n  k: v\nenabled: false\n---\n\nbody"
        )
        assert parsed["name"] == "code"
        assert parsed["display_name"] == "Code Skill"
        assert parsed["config"] == {"k": "v"}
        assert parsed["enabled"] is False


# ─── 2. 顶层 confidence 兜底 ──────────────────────────────────────

@pytest.fixture
def mock_llm_without_confidence(monkeypatch):
    async def no_context(*args, **kwargs):
        return ""

    async def no_skills(*args, **kwargs):
        return ""

    async def resolve_config(*args, **kwargs):
        return ModelConfig(
            provider="test", api_key="k", base_url="",
            model="m", api_format=ApiFormat.OPENAI_CHAT,
        )

    async def complete(config, messages, temperature=0.3, profile="flash"):
        # 模拟 LLM 漏返 confidence 与 semantic_context
        return json.dumps({
            "intent_type": "code_generation",
            "target_description": "写个接口",
            "requirements": [],
            "subtasks": [],
        })

    monkeypatch.setattr(intent_parser, "get_context_for_intent", no_context)
    monkeypatch.setattr(intent_parser, "get_skills_system_prompt", no_skills)
    monkeypatch.setattr(intent_parser, "resolve_first_agent_config", resolve_config)
    monkeypatch.setattr(intent_parser, "chat_completion_with_config", complete)


@pytest.mark.asyncio
async def test_top_level_confidence_filled(mock_llm_without_confidence):
    result = await parse_intent("写个接口", db=None)
    assert isinstance(result["confidence"], (int, float))
    assert 0 <= result["confidence"] <= 1
    assert result["confidence"] == result["semantic_context"]["confidence"]


# ─── 3. release_lock 异常语义 ─────────────────────────────────────

@pytest.mark.asyncio
async def test_release_lock_returns_false_on_redis_error(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(redis_client, "get_redis", boom)
    assert await redis_client.release_lock("some-lock", "token-123") is False


# ─── 4. stale 意图清理多 worker 去重 ──────────────────────────────

@pytest.mark.asyncio
async def test_stale_recovery_skipped_when_lock_held(monkeypatch):
    async def no_lock(*args, **kwargs):
        return None

    monkeypatch.setattr(redis_client, "acquire_lock", no_lock)
    fixed = await intent_service.fail_stale_parsing_intents()
    assert fixed == 0
