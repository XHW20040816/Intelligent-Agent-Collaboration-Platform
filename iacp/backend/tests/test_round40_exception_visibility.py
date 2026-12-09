"""畸形 Agent 输出不得被静默当成功；被吞异常必须可计数。"""
import pytest

from app.core.observability import (
    log_swallowed,
    reset_swallowed_counts,
    swallowed_counts,
)
from app.core.output_parsing import MalformedAgentOutput, _parse_output


def test_valid_json_contract_still_parses():
    parsed = _parse_output(
        '```json\n{"files": {"app/main.py": "print(1)"}, "language": "python"}\n```',
        "code_agent",
    )
    assert parsed["files"] == {"app/main.py": "print(1)"}
    assert parsed["language"] == "python"


def test_malformed_json_contract_raises_instead_of_becoming_code():
    with pytest.raises(MalformedAgentOutput, match="JSON 契约"):
        _parse_output(
            '```json\n{"files": {"app/main.py": "print(1)"}\n```',
            "code_agent",
        )


def test_unfenced_contract_prefix_with_broken_json_raises():
    with pytest.raises(MalformedAgentOutput):
        _parse_output('{"code": "def main(:', "code_agent")


def test_regular_fenced_code_with_braces_is_not_misjudged():
    parsed = _parse_output(
        "```javascript\nconst obj = { \"code\": 1 };\n```",
        "code_agent",
    )
    assert "const obj" in parsed["code"]


def test_swallowed_exception_counter_increments():
    reset_swallowed_counts()
    log_swallowed("tests", "demo", ValueError("boom"))
    log_swallowed("tests", "demo", ValueError("boom"))

    assert swallowed_counts() == {"tests:demo": 2}
    reset_swallowed_counts()


def test_backend_has_no_silent_exception_pass():
    """静态守卫：不允许再新增 `except Exception/BaseException: pass`。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in root.rglob("*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines[:-1]):
            if line.strip().startswith(("except Exception", "except BaseException")):
                if lines[i + 1].strip() == "pass":
                    offenders.append(f"{path.relative_to(root)}:{i + 1}")
    assert not offenders, "存在静默吞异常分支：" + ", ".join(offenders)
