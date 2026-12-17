"""前端提交钩子入口的两个换算规则。

钩子本身只是转调 npx，真正容易出错的是路径：pre-commit 传的是仓库根相对路径，
而 eslint/prettier 必须在 ``iacp/frontend`` 下执行。这里把三种入参形态都钉住，
避免以后改钩子时又在 Windows 上退回到 ``bash -c`` 的踩坑路径。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
_MODULE = None


def _module():
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("precommit_frontend", SCRIPTS_DIR / "precommit_frontend.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE


def test_repo_relative_path_is_stripped():
    mod = _module()
    assert mod._to_frontend_relative("iacp/frontend/src/api/client.ts") == str(Path("src/api/client.ts"))


def test_absolute_path_is_made_relative_to_frontend():
    mod = _module()
    absolute = mod.FRONTEND / "src" / "pages" / "Dashboard.tsx"
    assert mod._to_frontend_relative(str(absolute)) == str(Path("src/pages/Dashboard.tsx"))


def test_unrelated_path_passes_through_unchanged():
    mod = _module()
    assert mod._to_frontend_relative("README.md") == "README.md"


def test_unknown_tool_is_rejected_with_usage():
    mod = _module()
    assert mod.main(["ruff", "iacp/frontend/src/api/client.ts"]) == 2


def test_missing_arguments_is_rejected():
    mod = _module()
    assert mod.main(["eslint"]) == 2
