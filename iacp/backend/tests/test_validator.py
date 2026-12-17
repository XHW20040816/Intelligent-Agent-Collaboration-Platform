"""执行结果验证器测试。"""
import pytest

from app.core.validator import (
    validate_execution_result,
    validate_execution_result_simple,
)


@pytest.mark.asyncio
class TestValidateExecutionResult:
    """全量校验入口测试。"""

    async def test_code_agent_valid(self):
        result = await validate_execution_result("code_agent", {
            "code": "import os\ndef main():\n    print('hello')\nif __name__ == '__main__':\n    main()\n",
            "language": "python",
        })
        assert result.passed

    async def test_code_agent_missing_field(self):
        result = await validate_execution_result("code_agent", {"code": "print(1)"})
        assert not result.passed
        assert any("language" in e for e in result.errors)

    async def test_code_agent_empty_code(self):
        result = await validate_execution_result("code_agent", {"code": "", "language": "python"})
        assert not result.passed
        assert any("空输出" in e for e in result.errors)

    async def test_code_agent_short_code(self):
        result = await validate_execution_result("code_agent", {"code": "x=1", "language": "python"})
        assert result.passed  # 结构通过
        assert any("较短" in w for w in result.warnings) or any("关键字" in w for w in result.warnings)

    async def test_code_agent_no_keywords_warning(self):
        result = await validate_execution_result("code_agent", {
            "code": "a = 1\nb = 2\nc = a + b\nprint(c)\n",
            "language": "python",
        })
        # 结构通过但应该触发关键字警告
        assert result.passed
        assert any("关键字" in warning for warning in result.warnings)

    async def test_code_agent_error_like_response(self):
        # 模型返回的是一句错误文本而不是代码：必须判失败触发重跑，
        # 否则它会被写成 .py 文件，把整个项目打成"编译未通过"。
        result = await validate_execution_result("code_agent", {
            "code": "error: something went wrong during generation",
            "language": "python",
        })
        assert not result.passed
        assert any("输出不是有效代码" in e for e in result.errors)

    async def test_test_agent_truncated_marker_rejected(self):
        # 推理模型把 max_tokens 花在思考上时，正文只剩 "<tool_call>" 这类残片
        result = await validate_execution_result("test_agent", {
            "tests": "<tool_call>",
            "language": "python",
        })
        assert not result.passed
        assert any("输出不是有效代码" in e for e in result.errors)

    async def test_test_agent_valid(self):
        result = await validate_execution_result("test_agent", {
            "tests": "def test_addition():\n    assert 1 + 1 == 2\n\ndef test_subtraction():\n    assert 2 - 1 == 1\n",
        })
        assert result.passed

    async def test_review_agent_valid(self):
        result = await validate_execution_result("review_agent", {
            "review": "代码质量: 7/10。安全问题: 无重大漏洞。\n建议: 添加输入校验。\n性能: 无明显问题。\n",
        })
        assert result.passed

    async def test_doc_agent_valid(self):
        result = await validate_execution_result("doc_agent", {
            "documentation": "# API 文档\n\n## 概述\n本接口提供用户认证功能。\n\n## 参数\n- username: 用户名\n- password: 密码\n",
        })
        assert result.passed

    async def test_not_dict(self):
        result = await validate_execution_result("code_agent", "not_a_dict")
        assert not result.passed
        assert any("dict" in e for e in result.errors)

    async def test_extra_field_warning(self):
        result = await validate_execution_result("code_agent", {
            "code": "import os\nprint('ok')\n",
            "language": "python",
            "extra_field": "should warn",
        })
        warning_texts = " ".join(result.warnings)
        assert "extra_field" in warning_texts

    async def test_wrong_type(self):
        result = await validate_execution_result("code_agent", {
            "code": 123,
            "language": "python",
        })
        assert not result.passed
        assert any("类型" in e for e in result.errors)


@pytest.mark.asyncio
class TestValidateSimple:
    """兼容接口测试。"""

    async def test_ok_no_warnings(self):
        ok, msg = await validate_execution_result_simple("code_agent", {
            "code": "import os\ndef main():\n    pass\n",
            "language": "python",
        })
        assert ok
        assert msg == "OK" or "OK" in msg

    async def test_fail(self):
        ok, msg = await validate_execution_result_simple("code_agent", {"code": ""})
        assert not ok

    async def test_warnings_in_msg(self):
        ok, msg = await validate_execution_result_simple("code_agent", {
            "code": "x = 1\nprint(x)\n",
            "language": "python",
        })
        assert ok
        assert "warnings" in msg.lower()
