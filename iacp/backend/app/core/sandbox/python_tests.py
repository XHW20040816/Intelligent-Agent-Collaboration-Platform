"""`sandbox` 的 python_tests 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from app.config import settings
from app.core import container
from app.core.process_limits import (
    has_limit_failure,
)

from . import constants, results, runtime, workspace


def _find_python_tests(root: Path) -> list[str]:
    """社区约定的 Python 测试文件：test_*.py / *_test.py。"""
    return [
        rel for rel in workspace._iter_rel_paths(root)
        if rel.endswith(".py") and constants._PY_TEST_FILE_RE.search(rel)
    ]


def _pytest_summary(text: str) -> str:
    matches = constants._PYTEST_SUMMARY_RE.findall(text or "")
    if matches:
        return "pytest: " + " ".join(matches[-1].split())[:200]
    # `pytest -q` 的结尾可能只有 "1 passed in 0.02s"，没有 ===== 分隔线
    for line in reversed((text or "").splitlines()):
        if re.search(r"\b\d+\s+(?:passed|failed|error|skipped)\b", line, re.I):
            return "pytest: " + line.strip("= ")[:200]
    return ""


def _pytest_failed_files(text: str, known: list[str]) -> list[str]:
    files = [
        path.replace("\\", "/")
        for path in constants._PYTEST_FAILED_RE.findall(text or "")
        if path.replace("\\", "/") in known
    ]
    if not files and known:
        # 收集阶段就失败（如 conftest 导入错误）时没有 FAILED 行，退化为
        # 把第一个测试文件作为问题现场，供修复轮定位测试节点。
        files = [known[0]]
    return list(dict.fromkeys(files))


def _pythonpath(root: Path, deps_dir: str = "") -> str:
    paths = [str(root)]
    if deps_dir:
        paths.append(deps_dir)
    return os.pathsep.join(paths)


def _has_requirements(root: Path) -> bool:
    req = root / "requirements.txt"
    if not req.is_file():
        return False
    for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            return True
    return False


async def _install_host_deps(
    root: Path, timeout: int
) -> tuple[results.StageResult | None, str]:
    """宿主路径的依赖安装：把 requirements 装进项目内临时 target。

    只在"这一轮确实会在主机上执行生成代码"时做：
    - isolation=off，或 auto 且 Docker 不可用；
    - isolation=on 时容器不可用会直接拒绝执行，不在主机装依赖；
    - Docker 可用时不装，镜像构建阶段已经装过同样的 requirements。
    """
    if not _has_requirements(root):
        return None, ""
    mode = container.isolation_mode()
    if mode == "on":
        return None, ""
    if mode == "auto" and await container.docker_ready():
        return None, ""

    deps_dir = root / ".sandbox_deps"
    shutil.rmtree(deps_dir, ignore_errors=True)
    deps_dir.mkdir(parents=True, exist_ok=True)
    code, out, err = await runtime._run_cmd(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-warn-script-location",
            "--no-cache-dir",
            # 只装 wheel，避免构建 sdist 时执行第三方 setup.py
            "--only-binary=:all:",
            "--timeout",
            "30",
            "--retries",
            "1",
            "--target",
            str(deps_dir),
            "-r",
            str(root / "requirements.txt"),
        ],
        cwd=root,
        timeout=timeout,
        env_extra={"PIP_NO_INPUT": "1", "PYTHONPATH": str(root)},
        limited=True,
    )

    stage = results.StageResult("deps", True)
    if code == 0:
        stage.warnings.append(f"宿主依赖已安装到 {deps_dir.name}（--only-binary）")
        return stage, str(deps_dir)

    # 环境装不上依赖不是生成代码的错：不判 broken，但必须让结论变成"未完整验证"。
    stage.skipped = "依赖安装失败"
    stage.degraded = (
        f"requirements.txt 依赖安装失败（退出码 {code}），"
        f"已跳过 import/测试/启动验证：{workspace._truncate(err or out, 400)}"
    )
    return stage, ""


async def _run_python_tests(
    root: Path, test_files: list[str], timeout: int, deps_dir: str = ""
) -> tuple[results.StageResult, list[str]]:
    """真正运行生成的 pytest 测试，而不是只看测试文件"长得像测试"。"""
    stage = results.StageResult("test", True)
    if not test_files:
        stage.skipped = "未发现测试文件"
        stage.warnings.append("未发现测试文件，功能正确性没有测试证据")
        return stage, []

    files = test_files[:50]
    code, out, err, iso_note = await runtime._execute_generated(
        root,
        "python",
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files],
        ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", *files],
        timeout,
        env_extra={
            "PYTHONPATH": _pythonpath(root, deps_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
    )
    stage.warnings.append(iso_note)
    combined = (err or "") + "\n" + (out or "")

    if err.startswith(container.ISOLATION_REFUSAL_MARK):
        stage.skipped = "容器隔离不可用"
        stage.degraded = err.strip().splitlines()[0]
        return stage, []
    if iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note
    if has_limit_failure(err):
        if settings.sandbox_require_limits:
            stage.ok = False
            stage.errors.append(err.strip().splitlines()[0])
            return stage, []
        stage.degraded = "沙箱 OS 级资源限制未生效，本次测试执行没有 CPU/内存/进程数上限"

    if "No module named 'pytest'" in combined or "No module named pytest" in combined:
        stage.skipped = "未安装 pytest"
        stage.degraded = "发现测试文件但运行器 pytest 不可用，未执行测试"
        return stage, []

    summary = _pytest_summary(combined)
    if summary:
        stage.warnings.append(summary)

    if re.search(r"collected 0 items|no tests ran", combined, re.IGNORECASE):
        # 有测试文件但没有可执行用例：不能据此宣称功能正确，也不该把项目判死
        stage.skipped = "没有可执行用例"
        stage.degraded = "发现测试文件但没有可执行用例，功能正确性未验证"
        return stage, []

    if code == 0:
        return stage, []

    failed = _pytest_failed_files(combined, test_files)
    stage.ok = False
    stage.errors.append(
        f"生成的测试未通过（退出码 {code}）：{workspace._truncate(combined, 1500)}"
    )
    return stage, failed
