import pytest
from app.core.intent_parser import parse_intent

# 本模块为集成测试：parse_intent 内部依赖真实 LLM API（chat_completion）、
# RAG 知识库（ChromaDB）与数据库会话（AsyncSession）。在未配置真实 LLM API Key
# 的环境下无法执行，故整体跳过；如需运行，请在已注册可用 Agent 模型配置、
# 且具备数据库会话的完整后端环境下执行。
pytestmark = pytest.mark.skip(
    reason="集成测试：需真实 LLM API Key + ChromaDB + 数据库会话，当前环境未配置"
)

TEST_CASES = [
    "帮我用 Python 写一个用户登录接口",
    "审查这段 Java 代码的安全性",
    "为现有的 React 组件生成单元测试",
    "生成这个 REST API 的 Swagger 文档",
    "用 Python + FastAPI 实现用户注册、登录、JWT认证的完整模块，含测试和文档",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_input", TEST_CASES)
async def test_parse_intent_structure(user_input: str):
    result = await parse_intent(user_input)
    assert "intent_type" in result
    assert result["intent_type"] in [
        "code_generation", "code_review", "test_generation",
        "doc_generation", "full_cycle",
    ]
    assert "target_description" in result
    assert "subtasks" in result
    assert len(result["subtasks"]) >= 1
    assert 0 <= result["confidence"] <= 1
