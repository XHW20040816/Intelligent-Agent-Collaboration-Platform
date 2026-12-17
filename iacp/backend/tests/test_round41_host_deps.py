"""宿主路径也要能验证带第三方依赖的项目，而不是一律降级。"""
import pytest

from app.config import settings
from app.core import sandbox


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(tmp_path):
    _write(tmp_path / "app" / "__init__.py", "")
    _write(tmp_path / "app" / "main.py", "import thirdparty\n\nVALUE = 1\n")
    _write(
        tmp_path / "tests" / "test_main.py",
        "import thirdparty\nfrom app.main import VALUE\n\n"
        "def test_value():\n"
        "    assert VALUE == 1\n",
    )
    _write(tmp_path / "requirements.txt", "thirdparty==1.0.0\n")


@pytest.mark.asyncio
async def test_install_skipped_without_requirements(tmp_path):
    stage, deps = await sandbox._install_host_deps(tmp_path, 30)
    assert stage is None
    assert deps == ""


@pytest.mark.asyncio
async def test_install_skipped_when_docker_will_handle_it(tmp_path, monkeypatch):
    _write(tmp_path / "requirements.txt", "thirdparty==1.0.0\n")
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "auto")

    async def docker_ready(*args, **kwargs):
        return True

    monkeypatch.setattr(sandbox.container, "docker_ready", docker_ready)

    stage, deps = await sandbox._install_host_deps(tmp_path, 30)
    assert stage is None
    assert deps == ""


@pytest.mark.asyncio
async def test_host_verification_uses_installed_dependency_dir(tmp_path, monkeypatch):
    _project(tmp_path)
    monkeypatch.setattr(settings, "sandbox_install_deps", True)

    async def fake_install(root, timeout):
        deps = root / ".sandbox_deps"
        deps.mkdir(exist_ok=True)
        _write(deps / "thirdparty.py", "VALUE = 1\n")
        return sandbox.StageResult("deps", True), str(deps)

    monkeypatch.setattr(sandbox.python_tests, "_install_host_deps", fake_install)

    result = await sandbox.verify_project(
        tmp_path, language="python", entry_points=["app/main.py"], allow_run=False
    )

    deps_stage = next(s for s in result.stages if s.name == "deps")
    test_stage = next(s for s in result.stages if s.name == "test")
    assert deps_stage.ok
    assert test_stage.ok
    assert "passed" in " ".join(test_stage.warnings)
    assert not result.broken_files


@pytest.mark.asyncio
async def test_dependency_install_failure_degrades_instead_of_marking_broken(
    tmp_path, monkeypatch
):
    _project(tmp_path)
    monkeypatch.setattr(settings, "sandbox_install_deps", True)

    async def fake_install(root, timeout):
        stage = sandbox.StageResult("deps", True)
        stage.skipped = "依赖安装失败"
        stage.degraded = "requirements.txt 依赖安装失败（退出码 1）"
        return stage, ""

    monkeypatch.setattr(sandbox.python_tests, "_install_host_deps", fake_install)

    result = await sandbox.verify_project(
        tmp_path, language="python", entry_points=["app/main.py"], allow_run=False
    )

    assert result.ok
    assert not any(s.name == "test" for s in result.stages)
    assert any("依赖未就绪" in d for d in result.degraded)
    assert "未完成完整验证" in result.summary()
