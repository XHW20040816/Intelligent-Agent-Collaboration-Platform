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
async def test_parse_intent_explicit_model_clears_fallbacks(mock_llm, monkeypatch):
    """多模型评测显式传 model_config 时，兜底链必须清空，保证结果可归因。"""
    captured = {}

    async def capture(config, messages, temperature=0.3, profile="flash"):
        captured["config"] = config
        return json.dumps({
            "intent_type": "code_generation",
            "target_description": "t",
            "requirements": ["r"],
            "subtasks": [{
                "node_id": "1", "agent_type": "code_agent", "description": "d",
                "dependencies": [], "acceptance": ["a"], "files": ["x.py"], "priority": 5,
            }],
        }, ensure_ascii=False)

    monkeypatch.setattr(intent_parser, "chat_completion_with_config", capture)
    fallback = ModelConfig("other", "k2", "", "other-model", ApiFormat.OPENAI_CHAT)
    explicit = ModelConfig(
        provider="deepseek", api_key="k", base_url="", model="deepseek-flash",
        api_format=ApiFormat.OPENAI_CHAT, fallbacks=[fallback],
    )
    await parse_intent("写一个接口", db=None, model_config=explicit)
    assert captured["config"].model == "deepseek-flash"
    assert captured["config"].fallbacks == []  # 兜底链清空 → 结果可归因
    assert explicit.fallbacks == [fallback]  # 原配置不被就地修改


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
    # 模型没给 project_spec 时走兼容路径：不阻断，但也不能谎称审计通过
    assert result["project_spec"]["audit"]["enforced"] is False
    # 五元组字段即使模型漏写，也必须以显式默认值落进解析结果
    assert all(1 <= st["priority"] <= 5 for st in result["subtasks"])
    assert all(st["acceptance"] for st in result["subtasks"])


@pytest.mark.asyncio
async def test_priority_and_acceptance_are_persisted(mock_llm, monkeypatch):
    """模型显式返回的 priority/acceptance 必须原样进入解析结果。"""
    payload = {
        "intent_type": "code_generation",
        "target_description": "实现用户登录",
        "requirements": ["登录接口可用"],
        "constraints": {"language": "Python"},
        "project_spec": {
            "language": "python",
            "framework": "fastapi",
            "entry_points": ["app/main.py"],
            "file_tree": ["app/main.py", "app/api/login.py"],
        },
        "subtasks": [
            {
                "node_id": "1",
                "agent_type": "code_agent",
                "description": "实现登录接口",
                "dependencies": [],
                "files": ["app/api/login.py"],
                "priority": 5,
                "acceptance": ["POST /login 返回 200 或 401", "密码不以明文落库"],
            },
            {
                "node_id": "2",
                "agent_type": "code_agent",
                "description": "实现入口",
                "dependencies": ["1"],
                "files": ["app/main.py"],
                "priority": 4,
                "acceptance": ["app/main.py 可启动"],
            },
        ],
        "confidence": 0.9,
        "semantic_context": {"domain": "web_backend", "confidence": 0.9},
    }

    async def complete(config, messages, temperature=0.3, profile="flash"):
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(intent_parser, "chat_completion_with_config", complete)
    result = await parse_intent("实现用户登录", db=None)

    assert result["subtasks"][0]["priority"] == 5
    assert result["subtasks"][0]["acceptance"] == [
        "POST /login 返回 200 或 401",
        "密码不以明文落库",
    ]
    assert result["project_spec"]["audit"]["passed"] is True
    assert result["project_spec"]["audit"]["repaired"] is False


@pytest.mark.asyncio
async def test_duplicate_file_owner_is_repaired_before_task_creation(mock_llm, monkeypatch):
    """两个节点声明同一文件时，不能再只告警后交给落盘阶段互相覆盖。"""
    payload = {
        "intent_type": "code_generation",
        "target_description": "实现用户服务",
        "requirements": ["服务可启动"],
        "constraints": {"language": "Python"},
        "project_spec": {
            "language": "python",
            "entry_points": ["app/main.py"],
            "file_tree": ["app/main.py"],
        },
        "subtasks": [
            {
                "node_id": "1",
                "agent_type": "code_agent",
                "description": "写入口",
                "dependencies": [],
                "files": ["app/main.py"],
            },
            {
                "node_id": "2",
                "agent_type": "code_agent",
                "description": "也写入口",
                "dependencies": ["1"],
                "files": ["app/main.py"],
            },
        ],
        "confidence": 0.9,
        "semantic_context": {"domain": "web_backend", "confidence": 0.9},
    }

    async def complete(config, messages, temperature=0.3, profile="flash"):
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(intent_parser, "chat_completion_with_config", complete)
    result = await parse_intent("实现用户服务", db=None)

    all_files = [f for st in result["subtasks"] for f in st["files"]]
    assert len(all_files) == len(set(all_files)), all_files
    assert all(st["acceptance"] for st in result["subtasks"])
    audit = result["project_spec"]["audit"]
    assert audit["enforced"] is True
    assert audit["repaired"] is True
    assert audit["passed"] is True
    codes = {issue["code"] for issue in audit["issues_before"]}
    assert "duplicate_file_owner" in codes
