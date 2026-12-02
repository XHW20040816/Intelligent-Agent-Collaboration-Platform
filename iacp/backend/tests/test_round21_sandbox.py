"""第 21 轮：沙箱编译验证。

之前所有校验都停在 `ast.parse`：单文件语法对就算合格。但项目真正跑不跑得
起来，取决于跨文件 import、入口能否加载、依赖缺不缺。这里锁定三件事：

1. 编译不过必须被发现（这是"能起来"的硬门槛）；
2. 跨文件 import 写错必须被发现（`from app.models import User` 但文件不存在）；
3. 缺第三方依赖只算 warning——那是环境问题，不是生成代码的错。
"""
from __future__ import annotations

import pytest

from app.core.sandbox import verify_project


@pytest.mark.asyncio
async def test_ok_project_passes(tmp_path):
    (tmp_path / "app" / "models").mkdir(parents=True)
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "models" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "models" / "user.py").write_text(
        "class User:\n    name: str = ''\n", encoding="utf-8"
    )
    (tmp_path / "app" / "main.py").write_text(
        "from app.models.user import User\n\napp = User()\n", encoding="utf-8"
    )

    result = await verify_project(tmp_path, language="python", entry_points=["app/main.py"])
    assert result.ok is True
    assert result.broken_files == []
    assert [s.name for s in result.stages][0] == "compile"
    assert "通过" in result.summary()


@pytest.mark.asyncio
async def test_syntax_error_is_reported_with_file(tmp_path):
    (tmp_path / "main.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    result = await verify_project(tmp_path, language="python", entry_points=["main.py"])
    assert result.ok is False
    assert result.broken_files == ["main.py"]
    assert any("main.py" in e for stage in result.stages for e in stage.errors)


@pytest.mark.asyncio
async def test_missing_internal_module_fails_import(tmp_path):
    """内部模块写错是最常见的"语法全对但跑不起来"。"""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "main.py").write_text(
        "from app.models import User\n\napp = User()\n", encoding="utf-8"
    )

    result = await verify_project(tmp_path, language="python", entry_points=["app/main.py"])
    assert result.ok is False
    import_stage = next(s for s in result.stages if s.name == "import")
    assert import_stage.ok is False
    assert "内部模块缺失" in import_stage.errors[0]


@pytest.mark.asyncio
async def test_missing_third_party_dependency_is_warning(tmp_path):
    """环境没装某个三方包不代表生成代码有问题，不能判死。"""
    (tmp_path / "main.py").write_text(
        "from definitely_not_installed_pkg import thing\n\nvalue = thing()\n",
        encoding="utf-8",
    )

    result = await verify_project(tmp_path, language="python", entry_points=["main.py"])
    assert result.ok is True
    import_stage = next(s for s in result.stages if s.name == "import")
    assert import_stage.ok is True
    assert any("definitely_not_installed_pkg" in w for w in import_stage.warnings)


@pytest.mark.asyncio
async def test_missing_dir_is_not_a_failure(tmp_path):
    result = await verify_project(tmp_path / "nope", language="python")
    assert result.ok is True


@pytest.mark.asyncio
async def test_pycache_and_venv_are_not_treated_as_project_files(tmp_path):
    """venv 里有几万个 .py，扫进去会让验证跑成分钟级。"""
    (tmp_path / "venv" / "lib").mkdir(parents=True)
    (tmp_path / "venv" / "lib" / "bad.py").write_text("def x(:\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")

    result = await verify_project(tmp_path, language="python", entry_points=["main.py"])
    assert result.ok is True
    assert result.broken_files == []
