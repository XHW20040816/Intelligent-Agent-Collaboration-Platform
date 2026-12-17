"""运行时崩溃必须记 degraded，而不是归因成"某个文件有语法错误"。

2026-12-15 的 CI 事故就是这条边界破了：node 因 RLIMIT_NPROC 过低 abort，
`_compile_node` 把 stderr 的崩溃堆栈当成 ``fake_tsc.js`` 的语法错误，测试断言
``broken_files == ['src/bad.ts']`` 于是失败，看着像学生代码写错，实际是沙箱限制
配错。这个模块最坏的失效方式就是"环境问题伪装成代码问题"，这里逐层钉住。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from app.core import sandbox

_CRASH_STDERR = (
    "# node[6649]: std::unique_ptr<...>::Start() at ../src/node_platform.cc:104\n"
    "# Assertion failed: (0) == (uv_thread_create(t.get(), start_thread, this))\n"
    "----- Native stack trace -----\n"
)


def _make_project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "bad.ts").write_text("export const x: string = 1;\n", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text('{"include": ["src"]}', encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "bad.js").write_text("var a = 1;\n", encoding="utf-8")
    return tmp_path


def test_crash_markers_and_signal_death():
    assert sandbox._is_runtime_crash(-6, "")
    assert sandbox._is_runtime_crash(2, _CRASH_STDERR)
    assert sandbox._is_runtime_crash(134, "Fatal process OOM in Failed to reserve memory")
    # 正常的语法错误 / 类型错误不是崩溃
    assert not sandbox._is_runtime_crash(1, "bad.js:2\nSyntaxError: Unexpected token")
    assert not sandbox._is_runtime_crash(2, "src/bad.ts(1,1): error TS2322: Type 'number'…")


def test_compile_node_crash_is_degraded_not_broken(monkeypatch, tmp_path):
    project = _make_project(tmp_path)

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        if args[:2] == ["node", "--version"]:
            return 0, "v22.0.0\n", ""
        return -6, "", _CRASH_STDERR

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", fake_run_cmd)
    stage = asyncio.run(sandbox._compile_node(project, timeout=30))
    assert stage.ok is True, "崩溃不该把阶段判成失败"
    assert stage.errors == [], f"崩溃不该产出文件级错误：{stage.errors}"
    assert "崩溃" in stage.degraded
    assert stage.warnings, "原始崩溃输出必须留证"


def test_compile_node_real_syntax_error_still_broken(monkeypatch, tmp_path):
    project = _make_project(tmp_path)

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        if args[:2] == ["node", "--version"]:
            return 0, "v22.0.0\n", ""
        return 1, "", "bad.js:2\nSyntaxError: Unexpected token '}'\n"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", fake_run_cmd)
    stage = asyncio.run(sandbox._compile_node(project, timeout=30))
    assert stage.ok is False
    assert stage.errors and stage.errors[0].startswith("bad.js:")
    assert stage.degraded == ""


def test_typecheck_crash_is_degraded(monkeypatch, tmp_path):
    project = _make_project(tmp_path)

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return -6, "", _CRASH_STDERR

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", fake_run_cmd)
    monkeypatch.setattr(sandbox.node, "_find_tsc", lambda: ["tsc"])
    stage, broken, degraded = asyncio.run(
        sandbox._typecheck_ts(project, timeout=30)
    )
    assert stage.ok is True
    assert broken == [], f"崩溃不该归因到文件：{broken}"
    assert degraded, "没做成类型检查必须给出降级原因"
    assert "崩溃" in stage.degraded
