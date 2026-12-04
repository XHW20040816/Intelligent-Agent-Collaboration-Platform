import json

import pytest

from app.core import intent_parser
from app.core.intent_parser import parse_intent
from app.core.llm_client import ApiFormat, ModelConfig

TEST_CASES = [
    ("帮我用 Python 写一个用户登录接口", "code_generation"),
    ("审查这段 Java 代码的安全性", "code_review"),
    ("为现有的 React 组件生成单元测试", "test_generation"),
    ("生成这个 REST API 的 Swagger 文档", "doc_generation"),
    ("用 Python + FastAPI 实现用户注册、登录、JWT认证的完整模块，含测试和文档", "full_cycle"),
]


@pytest.fixture
def mock_llm(monkeypatch):
    async def no_context(*args, **kwargs):
        return ""

    async def no_skills(*args, **kwargs):
        return ""

    async def resolve_config(*args, **kwargs):
        return ModelConfig(
            provider="test",
            api_key="test-key",
            base_url="",
            model="test-model",
            api_format=ApiFormat.OPENAI_CHAT,
        )

    async def complete(config, messages, temperature=0.3, profile="flash"):
        intent_type = next(
            expected for text, expected in TEST_CASES if text in messages[-1]["content"]
        )
        return json.dumps({
            "intent_type": intent_type,
            "target_description": "完成用户要求的软件开发任务",
            "requirements": ["功能正确", "包含必要测试"],
            "constraints": {"language": "Python"},
            "subtasks": [
                {
                    "node_id": "code",
                    "agent_type": "code_agent",
                    "description": "生成代码",
                    "dependencies": [],
                },
                {
                    "node_id": "test",
                    "agent_type": "test_agent",
                    "description": "生成测试",
                    "dependencies": ["code"],
                },
            ],
            "confidence": 0.95,
            "semantic_context": {
                "domain": "web_backend",
                "terms": {"JWT": "JSON Web Token"},
                "constraints": ["需要认证"],
                "confidence": 0.9,
            },
        }, ensure_ascii=False)

    monkeypatch.setattr(intent_parser, "get_context_for_intent", no_context)
    monkeypatch.setattr(intent_parser, "get_skills_system_prompt", no_skills)
    monkeypatch.setattr(intent_parser, "resolve_first_agent_config", resolve_config)
    monkeypatch.setattr(intent_parser, "chat_completion_with_config", complete)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_input,expected_type", TEST_CASES)
async def test_parse_intent_structure(user_input, expected_type, mock_llm):
    result = await parse_intent(user_input, db=None)

    assert result["intent_type"] == expected_type
    assert result["target_description"]
    assert len(result["subtasks"]) == 2
    assert result["subtasks"][1]["dependencies"] == ["1"]
    assert 0 <= result["confidence"] <= 1
    assert result["semantic_context"]["domain"] == "web_backend"
