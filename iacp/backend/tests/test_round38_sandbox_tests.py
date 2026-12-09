"""沙箱必须真正运行生成的测试，而不是只做编译/import 检查。"""
import pytest

from app.core.sandbox import verify_project


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(tmp_path, test_body: str | None):
    _write(tmp_path / "app" / "__init__.py", "")
    _write(tmp_path / "app" / "main.py", "VALUE = 1\n")
    if test_body is not None:
        _write(tmp_path / "tests" / "test_main.py", test_body)


@pytest.mark.asyncio
async def test_generated_passing_test_is_actually_executed(tmp_path):
    _project(
        tmp_path,
        "from app.main import VALUE\n\n"
        "def test_value():\n"
        "    assert VALUE == 1\n",
    )

    result = await verify_project(
        tmp_path, language="python", entry_points=["app/main.py"], allow_run=False
    )

    test_stage = next(s for s in result.stages if s.name == "test")
    assert result.ok
    assert test_stage.ok
    # 真正执行过 pytest 的证据：解析出了 "N passed" 摘要
    assert any("passed" in w for w in test_stage.warnings)
    if not test_stage.degraded:
        assert result.summary() == "编译与测试验证通过"


@pytest.mark.asyncio
async def test_generated_failing_test_marks_project_broken(tmp_path):
    _project(
        tmp_path,
        "from app.main import VALUE\n\n"
        "def test_value():\n"
        "    assert VALUE == 2\n",
    )

    result = await verify_project(
        tmp_path, language="python", entry_points=["app/main.py"], allow_run=False
    )

    assert not result.ok
    assert "tests/test_main.py" in result.broken_files
    assert any("生成的测试未通过" in e for s in result.stages for e in s.errors)


@pytest.mark.asyncio
async def test_no_tests_keeps_compile_only_verdict(tmp_path):
    _project(tmp_path, None)

    result = await verify_project(
        tmp_path, language="python", entry_points=["app/main.py"], allow_run=False
    )

    assert result.ok
    assert not any(s.name == "test" for s in result.stages)
    assert result.summary() == "编译验证通过"
