"""覆盖率补充：沙箱验证中的确定性辅助函数。

只覆盖 app/core/sandbox.py 的纯函数与文件系统辅助函数，不触发真实编译、
依赖安装或网络访问；异步执行链路（子进程、容器）由既有用例覆盖。
所有断言以源码实际行为为准。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from app.core import sandbox
from app.core.sandbox import (
    SandboxResult,
    StageResult,
    _copy_tree_for_container_ctx,
    _copy_tree_for_sandbox,
    _find_js_entry,
    _find_service_file,
    _find_tsc,
    _guess_language,
    _has_requirements,
    _iter_rel_paths,
    _local_module_exists,
    _module_name_for,
    _parse_compileall,
    _pick_entries,
    _pick_ts_config,
    _pytest_failed_files,
    _pytest_summary,
    _pythonpath,
    _read_entry_text,
    _read_package_json,
    _relativize,
    _static_import_check,
    _top_level_modules,
    _truncate,
)


def _write(path: Path, text: str = "x") -> None:
    """写入文件并自动创建父目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- 语言判断与截断 ---

def test_guess_language_prefers_majority_extension():
    assert _guess_language(["a.py", "b.py", "c.js"]) == "python"
    assert _guess_language(["a.ts", "b.tsx", "c.js"]) == "typescript"
    assert _guess_language(["a.mjs", "b.cjs", "c.js"]) == "javascript"


def test_guess_language_accepts_mapping_and_ties():
    # 平票时 max 返回先出现的键：字典顺序里 python 在前
    assert _guess_language({"a.py": "", "b.js": ""}) == "python"
    assert _guess_language({"a.jsx": "", "b.jsx": ""}) == "javascript"


def test_guess_language_unknown_extension():
    assert _guess_language([]) == "unknown"
    assert _guess_language(["README.md", "Dockerfile", "x.rb"]) == "unknown"
    assert _guess_language({"a.txt": "", "b": ""}) == "unknown"


def test_truncate_short_text_and_none():
    assert _truncate(None) == ""
    assert _truncate("  hello  ") == "hello"
    assert _truncate("abc", limit=3) == "abc"


def test_truncate_long_text_marks_cut():
    out = _truncate("x" * 10, limit=4)
    assert out.startswith("xxxx")
    assert out.endswith("（输出已截断）")
    assert len(out) == 4 + len("\n…（输出已截断）")


# --- 目录复制 ---

def test_copy_tree_for_sandbox_skips_cache_deps_and_artifacts(tmp_path):
    src = tmp_path / "src"
    _write(src / "main.py")
    _write(src / "app" / "__init__.py")
    _write(src / "__pycache__" / "main.cpython-311.pyc")
    _write(src / "node_modules" / "pkg" / "index.js")
    _write(src / "dist" / "bundle.js")
    _write(src / "keep.tmp")
    _write(src / "keep.pyc")
    dst = tmp_path / "dst"

    copied = _copy_tree_for_sandbox(src, dst)

    assert copied == 2
    assert (dst / "main.py").is_file()
    assert (dst / "app" / "__init__.py").is_file()
    assert not (dst / "__pycache__").exists()
    assert not (dst / "node_modules").exists()
    assert not (dst / "dist").exists()
    assert not (dst / "keep.tmp").exists()
    assert not (dst / "keep.pyc").exists()


def test_copy_tree_for_sandbox_respects_max_files(tmp_path):
    src = tmp_path / "src"
    for index in range(5):
        _write(src / f"f{index}.py")
    dst = tmp_path / "dst"

    copied = _copy_tree_for_sandbox(src, dst, max_files=2)

    assert copied == 2
    assert len(list(dst.rglob("*.py"))) == 2


def test_copy_tree_for_sandbox_skips_oversize_file(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "big.bin").write_bytes(b"0" * (2 * 1024 * 1024 + 1))
    _write(src / "small.txt")
    dst = tmp_path / "dst"

    assert _copy_tree_for_sandbox(src, dst) == 1
    assert not (dst / "big.bin").exists()
    assert (dst / "small.txt").is_file()


def test_copy_tree_for_container_ctx_keeps_dist_and_drops_node_modules(tmp_path):
    src = tmp_path / "src"
    _write(src / "package.json", "{}")
    _write(src / "dist" / "index.js")
    _write(src / "build" / "server.js")
    _write(src / "node_modules" / "pkg" / "index.js")
    _write(src / "app.log")
    _write(src / "stale.tmp")
    _write(src / "a.pyc")
    dst = tmp_path / "ctx"

    copied = _copy_tree_for_container_ctx(src, dst)

    assert copied == 3
    assert (dst / "dist" / "index.js").is_file()
    assert (dst / "build" / "server.js").is_file()
    assert (dst / "package.json").is_file()
    assert not (dst / "node_modules").exists()
    assert not (dst / "app.log").exists()
    assert not (dst / "stale.tmp").exists()
    assert not (dst / "a.pyc").exists()


def test_copy_tree_for_container_ctx_respects_max_files(tmp_path):
    src = tmp_path / "src"
    for index in range(4):
        _write(src / f"chunk{index}.js")
    dst = tmp_path / "ctx"

    assert _copy_tree_for_container_ctx(src, dst, max_files=3) == 3
    assert len(list(dst.rglob("*.js"))) == 3


def test_copy_tree_for_sandbox_handles_stat_error(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _write(src / "a.py")
    dst = tmp_path / "dst"

    def _raise_oserror(self):
        raise OSError("stat denied")

    monkeypatch.setattr(sandbox.Path, "stat", _raise_oserror)
    assert _copy_tree_for_sandbox(src, dst) == 0


def test_copy_tree_for_sandbox_handles_copy_error(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _write(src / "a.py")
    dst = tmp_path / "dst"

    def _raise_oserror(*_args, **_kwargs):
        raise OSError("copy denied")

    monkeypatch.setattr(sandbox.shutil, "copy2", _raise_oserror)
    assert _copy_tree_for_sandbox(src, dst) == 0


def test_copy_tree_for_container_ctx_handles_stat_error(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _write(src / "a.js")
    dst = tmp_path / "ctx"

    def _raise_oserror(self):
        raise OSError("stat denied")

    monkeypatch.setattr(sandbox.Path, "stat", _raise_oserror)
    assert _copy_tree_for_container_ctx(src, dst) == 0


def test_copy_tree_for_container_ctx_handles_copy_error(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _write(src / "a.js")
    dst = tmp_path / "ctx"

    def _raise_oserror(*_args, **_kwargs):
        raise OSError("copy denied")

    monkeypatch.setattr(sandbox.shutil, "copy2", _raise_oserror)
    assert _copy_tree_for_container_ctx(src, dst) == 0


# --- compileall 输出解析 ---

def test_parse_compileall_empty_input():
    assert _parse_compileall("", "") == ([], [])
    assert _parse_compileall(None, None) == ([], [])


def test_parse_compileall_extracts_file_and_reason():
    stderr = (
        "*** Error compiling 'app/main.py'...\n"
        '  File "app/main.py", line 3\n'
        "    def broken(:\n"
        "        ^\n"
        "SyntaxError: invalid syntax\n"
    )

    errors, files = _parse_compileall(stderr, "")

    assert files == ["app/main.py"]
    assert errors[0].startswith("app/main.py: ")
    assert 'File "app/main.py", line 3' in errors[0]


def test_parse_compileall_multiple_errors():
    stderr = (
        "*** Error compiling 'a.py'...\nSyntaxError: bad\n"
        "*** Error compiling 'b/c.py'...\nIndentationError: bad indent\n"
    )

    errors, files = _parse_compileall(stderr, "")

    assert files == ["a.py", "b/c.py"]
    assert [err.split(":", 1)[0] for err in errors] == ["a.py", "b/c.py"]
    assert "SyntaxError: bad" in errors[0]
    assert "IndentationError: bad indent" in errors[1]


def test_parse_compileall_reads_stdout_too():
    errors, files = _parse_compileall("", "*** Error compiling 'x.py'...\nValueError: boom")

    assert files == ["x.py"]
    assert "ValueError: boom" in errors[0]


def test_parse_compileall_noise_without_errors_becomes_single_error():
    errors, files = _parse_compileall("Listing 'app'...\nCompiling 'app'...\n", "")

    assert files == []
    assert len(errors) == 1
    assert "Listing 'app'" in errors[0]


# --- 路径收敛 ---

def test_relativize_plain_dot_and_mixed_separators(tmp_path):
    root = tmp_path
    assert _relativize("", root) == ""
    assert _relativize("main.py", root) == "main.py"
    assert _relativize("./app/main.py", root) == "app/main.py"
    assert _relativize(".\\app\\main.py", root) == "app/main.py"
    assert _relativize("app\\models\\user.py", root) == "app/models/user.py"
    assert _relativize("app//main.py", root) == "app/main.py"


def test_relativize_absolute_inside_and_outside_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "app" / "main.py"
    target.parent.mkdir()
    target.write_text("", encoding="utf-8")

    assert _relativize(str(target), root) == "app/main.py"
    # 越界绝对路径退化为文件名，避免泄露宿主目录
    assert _relativize(str(tmp_path / "other" / "x.py"), root) == "x.py"


# --- 模块名与模块解析 ---

def test_module_name_for_paths():
    assert _module_name_for("app/main.py") == "app.main"
    assert _module_name_for(".\\app\\models\\user.py") == "app.models.user"
    assert _module_name_for("app/__init__.py") == "app.__init__"
    assert _module_name_for("Dockerfile") == "Dockerfile"


def test_top_level_modules_excludes_skip_and_hidden_dirs(tmp_path):
    _write(tmp_path / "main.py")
    _write(tmp_path / "setup.py")
    _write(tmp_path / "README.md")
    (tmp_path / "app").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / "__pycache__").mkdir()

    assert _top_level_modules(tmp_path) == {"main", "setup", "app"}


def test_top_level_modules_missing_root(tmp_path):
    assert _top_level_modules(tmp_path / "nope") == set()


def test_local_module_exists_package_and_file(tmp_path):
    _write(tmp_path / "pkg" / "__init__.py")
    _write(tmp_path / "pkg" / "mod.py")

    assert _local_module_exists(tmp_path, ["pkg"]) is True
    assert _local_module_exists(tmp_path, ["pkg", "__init__"]) is True
    assert _local_module_exists(tmp_path, ["pkg", "mod"]) is True
    assert _local_module_exists(tmp_path, []) is False
    assert _local_module_exists(tmp_path, [""]) is False
    assert _local_module_exists(tmp_path, ["pkg", "missing"]) is False
    # 文件模块后面不能接子模块
    assert _local_module_exists(tmp_path, ["pkg", "mod", "sub"]) is False
    assert _local_module_exists(tmp_path, ["nope"]) is False


def test_pythonpath_joins_root_and_deps(tmp_path):
    deps = tmp_path / ".sandbox_deps"
    assert _pythonpath(tmp_path) == str(tmp_path)
    assert _pythonpath(tmp_path, str(deps)) == str(tmp_path) + os.pathsep + str(deps)


def test_has_requirements_variants(tmp_path):
    assert _has_requirements(tmp_path) is False

    req = tmp_path / "requirements.txt"
    req.write_text("# 只有注释\n\n   \n", encoding="utf-8")
    assert _has_requirements(tmp_path) is False

    req.write_text("# 注释\nfastapi>=0.1\n", encoding="utf-8")
    assert _has_requirements(tmp_path) is True


# --- pytest 输出解析 ---

def test_pytest_summary_from_separator_line():
    text = "collected 4 items\n\n=== 3 passed, 1 failed in 0.12s ===\n"
    assert _pytest_summary(text) == "pytest: 3 passed, 1 failed in 0.12s"


def test_pytest_summary_from_quiet_tail():
    text = "no tests ran\n\n1 passed in 0.02s\n"
    assert _pytest_summary(text) == "pytest: 1 passed in 0.02s"


def test_pytest_summary_empty():
    assert _pytest_summary("") == ""
    assert _pytest_summary(None) == ""


def test_pytest_failed_files_filters_known_and_dedupes():
    text = (
        "FAILED tests/test_a.py::test_x - assert 1\n"
        "ERROR tests/test_b.py::test_y\n"
        "FAILED tests/test_a.py::test_z\n"
        "FAILED tests/test_other.py::test_w\n"
    )
    known = ["tests/test_a.py", "tests/test_b.py"]

    assert _pytest_failed_files(text, known) == ["tests/test_a.py", "tests/test_b.py"]


def test_pytest_failed_files_falls_back_to_first_known():
    assert _pytest_failed_files("", ["tests/test_a.py", "tests/test_b.py"]) == [
        "tests/test_a.py"
    ]
    assert _pytest_failed_files("ERROR: conftest.py import failed", ["x.py"]) == ["x.py"]
    assert _pytest_failed_files("", []) == []


def test_pytest_failed_files_normalizes_windows_paths():
    text = "FAILED tests\\test_a.py::test_x\n"
    assert _pytest_failed_files(text, ["tests/test_a.py"]) == ["tests/test_a.py"]


# --- 路径遍历与入口选择 ---

def test_iter_rel_paths_skips_cache_dirs_and_normalizes(tmp_path):
    _write(tmp_path / "main.py")
    _write(tmp_path / "app" / "util.py")
    _write(tmp_path / "__pycache__" / "x.pyc")
    _write(tmp_path / "node_modules" / "pkg" / "index.js")
    _write(tmp_path / ".git" / "HEAD")

    assert sorted(_iter_rel_paths(tmp_path)) == ["app/util.py", "main.py"]


def test_iter_rel_paths_missing_root(tmp_path):
    assert _iter_rel_paths(tmp_path / "missing") == []


def test_pick_entries_merges_declared_and_conventions(tmp_path):
    _write(tmp_path / "app" / "main.py")
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "manage.py")

    entries = _pick_entries(tmp_path, ["app\\main.py", "missing.py"])

    assert entries == ["app/main.py", "manage.py"]


def test_pick_entries_caps_at_three_and_skips_init(tmp_path):
    for name in ("main.py", "app.py", "run.py", "server.py"):
        _write(tmp_path / name)
    _write(tmp_path / "app" / "__init__.py")

    entries = _pick_entries(tmp_path, ["app/__init__.py"])

    assert entries == ["main.py", "app.py", "run.py"]
    assert all(not entry.endswith("__init__.py") for entry in entries)


def test_pick_entries_empty_project(tmp_path):
    assert _pick_entries(tmp_path, None) == []
    assert _pick_entries(tmp_path, []) == []


def test_read_entry_text_and_missing(tmp_path):
    _write(tmp_path / "app" / "main.py", "print('hi')\n")

    assert _read_entry_text(tmp_path, "app/main.py") == "print('hi')\n"
    assert _read_entry_text(tmp_path, "nope.py") == ""


def test_find_service_file_prefers_entries(tmp_path):
    _write(
        tmp_path / "app" / "main.py",
        "from fastapi import FastAPI\napp = FastAPI()\n",
    )

    assert _find_service_file(tmp_path, ["app/main.py"]) == "app/main.py"


def test_find_service_file_scans_when_no_entries(tmp_path):
    _write(
        tmp_path / "svc.py",
        "from flask import Flask\napp = Flask(__name__)\n",
    )

    assert _find_service_file(tmp_path, []) == "svc.py"


def test_find_service_file_returns_empty(tmp_path):
    _write(tmp_path / "util.py", "def add(a, b):\n    return a + b\n")

    assert _find_service_file(tmp_path, ["util.py"]) == ""


# --- Node/TS 辅助函数 ---

def test_read_package_json_variants(tmp_path):
    assert _read_package_json(tmp_path) == {}

    (tmp_path / "package.json").write_text("{bad json", encoding="utf-8")
    assert _read_package_json(tmp_path) == {}

    (tmp_path / "package.json").write_text("[1, 2]", encoding="utf-8")
    assert _read_package_json(tmp_path) == {}

    (tmp_path / "package.json").write_text(
        json.dumps({"main": "index.js"}), encoding="utf-8"
    )
    assert _read_package_json(tmp_path) == {"main": "index.js"}


def test_find_js_entry_prefers_package_main(tmp_path):
    _write(tmp_path / "dist" / "index.js")
    (tmp_path / "package.json").write_text(
        json.dumps({"main": "dist/index.js"}), encoding="utf-8"
    )

    assert _find_js_entry(tmp_path) == ("dist/index.js", "")


def test_find_js_entry_reads_start_script(tmp_path):
    _write(tmp_path / "server.js")
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"start": "node server.js"}}), encoding="utf-8"
    )

    assert _find_js_entry(tmp_path) == ("server.js", "")


def test_find_js_entry_falls_back_to_ts_source(tmp_path):
    _write(tmp_path / "src" / "index.ts", "export const a = 1;\n")

    assert _find_js_entry(tmp_path) == ("src/index.ts", "ts-source")


def test_find_js_entry_none(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"main": "../escape.js"}), encoding="utf-8"
    )

    assert _find_js_entry(tmp_path) == ("", "")


def test_pick_ts_config_prefers_tsconfig(tmp_path):
    assert _pick_ts_config(tmp_path) is None

    (tmp_path / "jsconfig.json").write_text("{}", encoding="utf-8")
    assert _pick_ts_config(tmp_path) == tmp_path / "jsconfig.json"

    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    assert _pick_ts_config(tmp_path) == tmp_path / "tsconfig.json"


def test_find_tsc_uses_global_lookup_only(monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)
    assert _find_tsc() is None

    monkeypatch.setattr(
        sandbox.shutil, "which", lambda _name: r"C:\tools\tsc.cmd"
    )
    assert _find_tsc() == [r"C:\tools\tsc.cmd"]


# --- 静态 import 检查 ---

def test_static_import_check_accepts_existing_internal_module(tmp_path):
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "app" / "models.py")
    _write(tmp_path / "app" / "main.py", "from app.models import User\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.name == "import"
    assert stage.ok is True
    assert broken == []
    assert stage.warnings == []


def test_static_import_check_flags_missing_internal_module(tmp_path):
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "app" / "main.py", "from app.models import User\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is False
    assert broken == ["app/main.py"]
    assert "内部模块缺失" in stage.errors[0]


def test_static_import_check_missing_external_is_warning(tmp_path):
    _write(tmp_path / "main.py", "import definitely_missing_pkg_xyz\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    warning = " ".join(stage.warnings)
    assert "未安装的第三方依赖" in warning
    assert "definitely_missing_pkg_xyz" in warning


def test_static_import_check_relative_import_missing(tmp_path):
    _write(tmp_path / "app" / "__init__.py", "from .models import User\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is False
    assert broken == ["app/__init__.py"]
    assert ".models" in stage.errors[0]


def test_static_import_check_dynamic_import_marks_degraded(tmp_path):
    _write(tmp_path / "main.py", "def load(name):\n    return __import__(name)\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    assert stage.degraded
    assert "动态导入" in stage.degraded


def test_static_import_check_literal_dynamic_internal_missing(tmp_path):
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "main.py", "__import__('app.missing')\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is False
    assert broken == ["main.py"]


def test_static_import_check_skips_syntax_error_and_non_python(tmp_path):
    _write(tmp_path / "broken.py", "def f(:\n")
    _write(tmp_path / "notes.txt", "from app.nope import x\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []


def test_static_import_check_plain_import_missing_internal(tmp_path):
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "main.py", "import app.missing\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is False
    assert broken == ["main.py"]


def test_static_import_check_plain_import_missing_external(tmp_path):
    _write(tmp_path / "main.py", "import another_missing_pkg_xyz\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    assert "another_missing_pkg_xyz" in " ".join(stage.warnings)


def test_static_import_check_from_missing_external_warns(tmp_path):
    _write(tmp_path / "main.py", "from from_missing_pkg_xyz import thing\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    assert "from_missing_pkg_xyz" in " ".join(stage.warnings)


def test_static_import_check_relative_import_beyond_top_is_ignored(tmp_path):
    _write(tmp_path / "main.py", "from ..foo import bar\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []


def test_static_import_check_ignores_calls_without_literal_args(tmp_path):
    _write(tmp_path / "main.py", "def load(name):\n    return __import__(name)\n\n__import__()\nprint('x')\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    # __import__(name) 无法静态解析，应如实降级
    assert stage.degraded


def test_static_import_check_dynamic_external_missing_warns(tmp_path):
    _write(tmp_path / "main.py", "__import__('yet_missing_pkg_xyz')\n")

    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    assert "yet_missing_pkg_xyz" in " ".join(stage.warnings)


def test_static_import_check_find_spec_failure_is_treated_missing(tmp_path, monkeypatch):
    _write(tmp_path / "main.py", "import spec_raises_pkg_xyz\n")

    def _raise(_name):
        raise ImportError("bad spec")

    monkeypatch.setattr(sandbox.importlib.util, "find_spec", _raise)
    stage, broken = _static_import_check(tmp_path)

    assert stage.ok is True
    assert broken == []
    assert "spec_raises_pkg_xyz" in " ".join(stage.warnings)


# --- 测试文件探测 ---

def test_find_python_tests_matches_community_conventions(tmp_path):
    _write(tmp_path / "test_root.py")
    _write(tmp_path / "pkg" / "test_mod.py")
    _write(tmp_path / "pkg" / "mod_test.py")
    _write(tmp_path / "pkg" / "helper.py")
    _write(tmp_path / "notes.txt")

    found = sandbox._find_python_tests(tmp_path)

    assert sorted(found) == ["pkg/mod_test.py", "pkg/test_mod.py", "test_root.py"]


def test_find_node_tests_reads_test_script(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8"
    )

    assert sandbox._find_node_tests(tmp_path) is True


def test_find_node_tests_ignores_placeholder_and_scans_files(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}
        ),
        encoding="utf-8",
    )
    assert sandbox._find_node_tests(tmp_path) is False

    _write(tmp_path / "src" / "app.test.ts", "it('x', () => {});\n")
    assert sandbox._find_node_tests(tmp_path) is True


def test_find_node_tests_detects_tests_directory(tmp_path):
    _write(tmp_path / "__tests__" / "app.js", "test('x', () => {});\n")

    assert sandbox._find_node_tests(tmp_path) is True


def test_js_service_file_uses_entry(tmp_path):
    _write(
        tmp_path / "server.js",
        "const express = require('express');\nconst app = express();\napp.listen(3000);\n",
    )

    assert sandbox._js_service_file(tmp_path) == "server.js"


def test_js_service_file_scans_other_files(tmp_path):
    _write(tmp_path / "src" / "app.ts", "server.listen(3000);\n")

    assert sandbox._js_service_file(tmp_path) == "src/app.ts"


def test_js_service_file_returns_empty(tmp_path):
    _write(tmp_path / "util.js", "module.exports = 1;\n")

    assert sandbox._js_service_file(tmp_path) == ""


# --- 结果结构 ---

def test_stage_result_to_dict_limits_and_optional_fields():
    assert StageResult("compile", False).to_dict() == {
        "name": "compile",
        "ok": False,
    }

    stage = StageResult(
        "test",
        False,
        errors=[f"e{index}" for index in range(12)],
        warnings=[f"w{index}" for index in range(12)],
        skipped="没有用例",
        degraded="未验证",
    )
    data = stage.to_dict()

    assert len(data["errors"]) == 10
    assert len(data["warnings"]) == 10
    assert data["skipped"] == "没有用例"
    assert data["degraded"] == "未验证"


def test_sandbox_result_to_dict_aggregates_and_limits():
    stages = [
        StageResult("compile", True, errors=["e1", "e2"], warnings=["w1"]),
        StageResult("test", False, warnings=["w2"]),
    ]
    result = SandboxResult(
        ok=False,
        language="python",
        stages=stages,
        duration_ms=12,
        broken_files=[f"f{index}.py" for index in range(25)],
        degraded=[f"d{index}" for index in range(6)],
        verified=True,
    )

    data = result.to_dict()

    assert data["ok"] is False
    assert data["language"] == "python"
    assert data["verified"] is True
    assert data["duration_ms"] == 12
    assert data["errors"] == ["e1", "e2"]
    assert data["warnings"] == ["w1", "w2"]
    assert len(data["broken_files"]) == 20
    assert len(data["degraded"]) == 5
    assert len(data["stages"]) == 2


def test_sandbox_summary_unverified_and_degraded():
    unverified = SandboxResult(ok=True, language="python", degraded=["x"], verified=False)
    assert unverified.summary() == "未做编译验证（x）"

    empty = SandboxResult(ok=True, language="python", verified=False)
    assert empty.summary() == "未做编译验证（没有可验证的内容）"

    partial = SandboxResult(ok=True, language="python", verified=True, degraded=["d"])
    assert partial.summary() == "编译通过，但未完成完整验证（d）"


def test_sandbox_summary_passed_variants():
    with_tests = SandboxResult(
        ok=True,
        language="python",
        verified=True,
        stages=[StageResult("test", True)],
    )
    assert with_tests.summary() == "编译与测试验证通过"

    compiled = SandboxResult(ok=True, language="python", verified=True)
    assert compiled.summary() == "编译验证通过"


def test_sandbox_summary_failure_variants():
    failed = SandboxResult(
        ok=False,
        language="python",
        stages=[
            StageResult("compile", False, errors=["bad syntax"]),
            StageResult("test", False),
        ],
    )
    assert failed.summary() == "compile: bad syntax"

    empty = SandboxResult(ok=False, language="python")
    assert empty.summary() == "编译验证未通过"
