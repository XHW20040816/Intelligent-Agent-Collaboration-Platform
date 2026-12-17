#!/usr/bin/env python
"""重新生成带 sha256 哈希的依赖锁文件（本地与 CI 通用）。

用法（必须在 Linux 环境，CI 或 Docker 容器内执行）：
    python scripts/lock_requirements.py

产物：
    backend/requirements.lock            基础镜像（requirements.txt 的完整传递依赖）
    backend/requirements-pro.lock        Pro 可选依赖（独立哈希锁）
    agents/shared/requirements.lock.txt  Agent 镜像

约束：
    - backend 以 requirements-base-constraints.txt 约束直接依赖版本，
      保证锁文件停留在已跑过完整测试的版本。
    - Pro 可选依赖无法并入基础锁（与 pydantic/packaging 等约束冲突），
      但本身仍必须是完整哈希锁。它由 uv 按 Docker 目标平台
      manylinux_2_28_x86_64 / Python 3.12 单独解析，因为 Pro 依赖中
      litellm 需要 manylinux_2_28，而 aiokafka 只发布 manylinux_2_17，
      用 pip 的单一 --platform 无法同时解析。
    - 生成后 Dockerfile 用 `pip install --require-hashes` 安装，哈希不匹配
      会直接构建失败。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

HEADER = (
    "# 由 scripts/lock_requirements.py 自动生成（pip-compile --generate-hashes），请勿手改。\n"
    "# 升级依赖：修改 requirements*.txt 后重新运行该脚本，并跑完整测试。\n"
)
PRO_HEADER = (
    "# 由 scripts/lock_requirements.py 自动生成（uv pip compile --generate-hashes），请勿手改。\n"
    "# 目标平台：manylinux_2_28_x86_64 / Python 3.12（对应 python:3.12-slim）。\n"
    "# 升级 Pro 依赖后必须重新生成该锁并跑 Pro 回归测试。\n"
)
PRO_PLATFORM = "manylinux_2_28_x86_64"
PRO_PYTHON_VERSION = "3.12"


def compile_pro_lock(backend: Path) -> None:
    """为 Pro 可选依赖生成独立哈希锁，目标与生产基础镜像一致。"""
    output_name = "requirements-pro.lock"
    tmp_name = f"{output_name}.new"
    cmd = [
        PY,
        "-m",
        "uv",
        "pip",
        "compile",
        "--generate-hashes",
        "--python-platform",
        PRO_PLATFORM,
        "--python-version",
        PRO_PYTHON_VERSION,
        "--output-file",
        tmp_name,
        "requirements-pro.txt",
        "-c",
        "requirements-base-constraints.txt",
    ]
    env = os.environ.copy()
    # 代理环境下并发下载容易触发 tunnel error；锁生成不要求极速，稳定性优先。
    env.setdefault("UV_HTTP_TIMEOUT", "300")
    env.setdefault("UV_CONCURRENT_DOWNLOADS", "1")
    env.setdefault("UV_CONCURRENT_BUILDS", "1")
    subprocess.run(cmd, cwd=backend, check=True, env=env)

    tmp = backend / tmp_name
    text = tmp.read_text(encoding="utf-8")
    if not text.startswith("# 由 scripts/lock_requirements.py"):
        tmp.write_text(PRO_HEADER + text, encoding="utf-8")
    tmp.replace(backend / output_name)
    print(f"[lock] {backend.name}/{output_name}")


def compile_lock(cwd: Path, output_name: str, *inputs: str, constraints: str = "") -> None:
    """生成 <output_name>.new → 加说明头 → 原子替换目标文件。"""
    tmp_name = f"{output_name}.new"
    # 先把现有锁文件复制到 .new，供 `--reuse-hashes` 复用未变包的哈希。
    # 否则每次升级少量包都要重新下载 torch/nvidia 等大包（网络不稳时
    # 反复断流），而它们的版本并未变化，哈希完全可复用。
    existing = cwd / output_name
    if existing.exists():
        shutil.copyfile(existing, cwd / tmp_name)
    cmd = [
        PY,
        "-m",
        "piptools",
        "compile",
        "--generate-hashes",
        "--reuse-hashes",
        # torch 运行期依赖 setuptools；不加该参数会导致锁缺少 setuptools，
        # 进而使 --require-hashes 安装失败。
        "--allow-unsafe",
    ]
    if constraints:
        cmd += ["--constraint", constraints]
    cmd += ["--output-file", tmp_name, *inputs]
    subprocess.run(cmd, cwd=cwd, check=True)

    tmp = cwd / tmp_name
    text = tmp.read_text(encoding="utf-8")
    if not text.startswith("# 由 scripts/lock_requirements.py"):
        tmp.write_text(HEADER + text, encoding="utf-8")
    tmp.replace(cwd / output_name)
    print(f"[lock] {cwd.name}/{output_name}")


def main() -> None:
    # 锁文件必须按镜像目标平台（Linux）生成：torch 在 Linux 会引入 nvidia-*
    # 运行期依赖，在 Windows 生成会缺这些条目，导致 Docker 构建时
    # --require-hashes 直接失败；反之 Windows 锁里也可能出现 uvloop 之类
    # 不支持 Windows 的包。因此本地非 Linux 一律拒绝，改由 CI 或 Docker 运行。
    if sys.platform != "linux":
        sys.exit(
            "锁文件必须在 Linux 环境生成（Docker 构建目标平台）。\n"
            "本地请用容器运行：\n"
            "  docker run --rm -v \"$PWD:/w\" -w /w python:3.12 "
            "bash -lc \"pip install 'pip-tools>=7.4,<8' && python scripts/lock_requirements.py\"\n"
            "（Windows PowerShell 把 $PWD 换成 ${PWD}）\n"
            "CI 会通过 .github/workflows/dependency-lock.yml 在 ubuntu 上自动校验。\n"
            "需要新锁时不用本地重生成：手动触发该 workflow，它会把 Linux 侧结果挂成\n"
            "artifact（regenerated-locks），取回后直接提交：\n"
            "  gh workflow run dependency-lock --ref main\n"
            "  gh run download <run-id> -n regenerated-locks -D <目录>"
        )

    backend = ROOT / "backend"
    compile_lock(
        backend,
        "requirements.lock",
        "requirements.txt",
        constraints="requirements-base-constraints.txt",
    )
    compile_pro_lock(backend)
    # Agent 输入本身就是精确版本，重新生成不会漂移
    compile_lock(ROOT / "agents" / "shared", "requirements.lock.txt", "requirements.txt")


if __name__ == "__main__":
    main()
