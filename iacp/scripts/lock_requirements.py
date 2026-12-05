#!/usr/bin/env python
"""重新生成带 sha256 哈希的依赖锁文件（本地与 CI 通用）。

用法（必须在 Linux 环境，CI 或 Docker 容器内执行）：
    python scripts/lock_requirements.py

产物：
    backend/requirements.lock            基础镜像（requirements.txt 的完整传递依赖）
    agents/shared/requirements.lock.txt  Agent 镜像

约束：
    - backend 以 requirements-base-constraints.txt 约束直接依赖版本，
      保证锁文件停留在已跑过完整测试的版本。
    - Pro 可选依赖（requirements-pro.txt）暂不做哈希锁定：上游
      langchain-core==0.3.80 要求 packaging<26，与基础锁冲突，无法合并为
      单一哈希锁；Dockerfile 改为“精确版本 + 基础约束”安装。
    - 生成后 Dockerfile 用 `pip install --require-hashes` 安装，哈希不匹配
      会直接构建失败。
"""
from __future__ import annotations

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
            "CI 会通过 .github/workflows/dependency-lock.yml 在 ubuntu 上自动校验。"
        )

    backend = ROOT / "backend"
    compile_lock(
        backend,
        "requirements.lock",
        "requirements.txt",
        constraints="requirements-base-constraints.txt",
    )
    # Agent 输入本身就是精确版本，重新生成不会漂移
    compile_lock(ROOT / "agents" / "shared", "requirements.lock.txt", "requirements.txt")


if __name__ == "__main__":
    main()
