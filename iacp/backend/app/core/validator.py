"""
执行结果验证器 — 按智能体类型的预期输出 Schema 做结构 + 类型 + 内容校验。
"""

from app.core.code_index import syntax_error

# ─── 各智能体预期输出 Schema ──────────────────────────────────────

EXPECTED_SCHEMAS: dict[str, dict[str, type | tuple]] = {
    "code_agent": {
        "language": str,
        # 两种兼容格式：单文件 {"code": "..."} 或多文件 {"files": {...}}
        # 至少存在 code 或 files 之一即通过
    },
    "test_agent": {
        "language": str,
    },
    "review_agent": {
        "review": str,
    },
    "doc_agent": {
        "documentation": str,
    },
    "plan_agent": {
        "plan": str,
    },
}

MIN_CONTENT_LENGTH: dict[str, dict[str, int]] = {
    "code_agent": {"code": 50},
    "test_agent": {"tests": 50},
    "review_agent": {"review": 100},
    "doc_agent": {"documentation": 100},
    "plan_agent": {"plan": 50},
}

# 代码类输出必须包含的关键特征（至少命中一个即通过）
CODE_KEYWORDS = ["import", "def ", "class ", "from ", "async ", "function", "const ", "let ", "var "]
TEST_KEYWORDS = ["test_", "def test", "assert", "pytest", "expect("]

# 语法检查只看能可靠判断的语言（syntax_error 内部同样只支持 py/json）
_LANG_FILE_EXT = {"python": "py", "py": "py", "json": "json"}


class ValidationResult:
    """结构化校验结果。"""

    def __init__(self):
        self.passed: bool = True
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def fail(self, reason: str) -> "ValidationResult":
        self.passed = False
        self.errors.append(reason)
        return self

    def warn(self, message: str) -> "ValidationResult":
        self.warnings.append(message)
        return self

    def merge(self, other: "ValidationResult") -> "ValidationResult":
        if not other.passed:
            self.passed = False
        self.errors.extend(other.errors)
        self.warnings.extend(other.warnings)
        return self

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "errors": self.errors,
            "warnings": self.warnings,
        }

    def __repr__(self) -> str:
        return f"ValidationResult(passed={self.passed}, errors={len(self.errors)}, warnings={len(self.warnings)})"


# ─── 校验入口 ──────────────────────────────────────────────────────

async def validate_execution_result(
    agent_type: str,
    output: dict,
    expected_schema: dict | None = None,
) -> ValidationResult:
    """校验子任务执行输出（兼容单文件和多文件格式）。

    校验层级:
    1. 结构校验 — 至少有一个有效产出（code/files/tests/review/documentation）
    2. 类型校验 — 各字段值类型是否正确
    3. 内容校验 — 代码输出是否有实质性内容
    """
    result = ValidationResult()

    if not isinstance(output, dict):
        return result.fail(f"输出类型错误: 期望 dict, 实际 {type(output).__name__}")

    min_lengths = MIN_CONTENT_LENGTH.get(agent_type, {})

    # ── code_agent / test_agent 特殊处理：支持多文件格式 ──
    if agent_type in ("code_agent", "test_agent"):
        has_content = False

        # 多文件格式：files 字段一旦出现，必须是 dict，否则不能绕过校验
        if "files" in output and not isinstance(output["files"], dict):
            result.fail(
                f"files 字段类型错误: 期望 dict, 实际 {type(output['files']).__name__}"
            )
        if "files" in output and isinstance(output["files"], dict):
            files_dict = output["files"]
            # 过滤掉元数据
            real_files = {k: v for k, v in files_dict.items() if not k.startswith("_")}
            if not real_files:
                # 可能是 JSON 解析后带了 _language 元数据但没有实际文件
                result.warn("多文件输出中无有效文件")
            else:
                for path, content in real_files.items():
                    if not isinstance(content, str):
                        return result.fail(f"文件内容类型错误: {path} 期望 str, 实际 {type(content).__name__}")
                    if len(content.strip()) < 20:
                        result.warn(f"文件内容较短: {path} ({len(content)} 字符)")
                        continue
                    # 语法检查：坏文件重试比写进项目更划算（项目级生成的下限保障）
                    err = syntax_error(path, content)
                    if err:
                        result.fail(f"文件语法错误: {path} ({err})")
                        continue
                    has_content = True
            if not has_content:
                result.fail("所有文件内容均过短或无实质内容")

        # 单文件格式 (兼容旧)
        _lang = output.get("language") if isinstance(output.get("language"), str) else "python"
        if "code" in output:
            if not isinstance(output["code"], str):
                result.fail(f"code 字段类型错误: 期望 str, 实际 {type(output['code']).__name__}")
            else:
                result.merge(_validate_string_content("code", output["code"], agent_type, min_lengths, _lang))
                has_content = True

        if "tests" in output:
            if not isinstance(output["tests"], str):
                result.fail(f"tests 字段类型错误: 期望 str, 实际 {type(output['tests']).__name__}")
            else:
                result.merge(_validate_string_content("tests", output["tests"], agent_type, min_lengths, _lang))
                has_content = True

        if not has_content and "files" not in output:
            result.fail("输出中缺少 code/files/tests 等有效产物")

        # language 字段校验：code_agent 的 language 为必填字段
        if "language" in output:
            if not isinstance(output["language"], str):
                result.fail("language 字段类型错误: 期望 str")
        elif agent_type == "code_agent":
            result.fail("缺失必需字段: language")

        # 额外字段警告（code_agent / test_agent 合法字段之外的字段）
        known_keys = {"code", "files", "tests", "language", "_validation_warnings", "_language"}
        for extra in set(output.keys()) - known_keys:
            result.warn(f"额外输出字段: {extra}")

        return result

    # ── review_agent / doc_agent ──
    schema = expected_schema or EXPECTED_SCHEMAS.get(agent_type, {})
    for key, expected_type in schema.items():
        if key not in output:
            result.fail(f"缺失必需字段: {key}")
        else:
            val = output[key]
            if not isinstance(val, expected_type):
                result.fail(f"字段类型错误: {key} 期望 {expected_type.__name__}, 实际 {type(val).__name__}")
                continue
            if isinstance(val, str):
                result.merge(_validate_string_content(key, val, agent_type, min_lengths))

    # 额外字段警告
    known_keys = set(schema.keys()) | {"language", "files", "code", "tests", "_validation_warnings", "_language"}
    for extra in set(output.keys()) - known_keys:
        result.warn(f"额外输出字段: {extra}")

    return result


def _validate_string_content(
    key: str,
    value: str,
    agent_type: str,
    min_lengths: dict[str, int],
    language: str = "python",
) -> ValidationResult:
    result = ValidationResult()

    # 空内容
    stripped = value.strip()
    if not stripped:
        return result.fail(f"空输出: {key}")

    min_len = min_lengths.get(key, 0)
    if min_len > 0 and len(stripped) < min_len:
        # 代码类产物短得离谱时先做语法检查：推理模型把 max_tokens 全花在思考
        # 上时，正文常常只剩 "###"、"<tool_call>" 这类残片。这种内容一旦落盘，
        # 整个项目会被判成"编译未通过"，所以必须让节点失败重跑去重生成，
        # 而不是只给一条 warning 放过去。
        if agent_type in ("code_agent", "test_agent"):
            err = syntax_error(f"output.{_LANG_FILE_EXT.get(language.lower(), 'txt')}", stripped)
            if err:
                return result.fail(
                    f"输出不是有效代码: {key} 仅 {len(stripped)} 字符"
                    f"（{stripped[:40]!r}），{err}"
                )
        result.warn(f"输出较短: {key} 仅 {len(stripped)} 字符 (阈值 {min_len})")

    # 代码类输出特征检测
    if agent_type == "code_agent" and key == "code":
        if not any(kw in stripped for kw in CODE_KEYWORDS):
            result.warn("代码输出中未检测到关键字(import/def/class 等)")
        if "error" in stripped.lower()[:100] and len(stripped) < 200:
            result.warn("输出开头包含 'error' 且内容较短，可能是 LLM 错误响应")

    if agent_type == "test_agent" and key == "tests":
        if not any(kw in stripped for kw in TEST_KEYWORDS):
            result.warn("测试输出中未检测到关键字(test_/assert/pytest 等)")

    return result


# ─── 校验结果转换为旧格式 (兼容性) ─────────────────────────────────

async def validate_execution_result_simple(
    agent_type: str,
    output: dict,
    expected_schema: dict | None = None,
) -> tuple[bool, str]:
    """兼容旧接口，返回 (passed, reason)。"""
    result = await validate_execution_result(agent_type, output, expected_schema)
    if result.passed:
        msg = "OK"
        if result.warnings:
            msg += f" (warnings: {', '.join(result.warnings)})"
        return True, msg
    return False, "; ".join(result.errors)
