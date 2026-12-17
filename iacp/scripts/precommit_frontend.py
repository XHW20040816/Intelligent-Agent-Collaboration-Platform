"""pre-commit 的前端钩子：转调仓库已锁定的 node_modules，不依赖 bash。

为什么不用 ``bash -c 'cd iacp/frontend && npx ...'``：
Windows 上 PATH 里的 ``bash`` 是 ``C:\\Windows\\system32\\bash.exe``（WSL 的空壳），
pre-commit 用 CreateProcess 起它时会报 ``execvpe(/bin/bash) failed``，
钩子直接失败——提交者只能 ``--no-verify``，门禁形同虚设。
Linux CI 上 bash 正常，但两套写法会让本地和远端行为分叉，统一走 Python：
pre-commit 本身就依赖 Python，这个入口在哪都能跑。

用法（由 .pre-commit-config.yaml 调用）::

    python iacp/scripts/precommit_frontend.py eslint <文件...>
    python iacp/scripts/precommit_frontend.py prettier <文件...>

文件由 pre-commit 以**仓库根相对路径**传入，这里换算成 ``iacp/frontend`` 相对路径，
再在 frontend 目录下执行，让 eslint/prettier 用前端自己的配置。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
REPO_ROOT = FRONTEND.parents[1]

# 每个工具固定要带的参数：钩子只做"就地修"，是否通过由退出码决定
TOOL_ARGS = {
    "eslint": ["--fix"],
    "prettier": ["--write"],
}


def _to_frontend_relative(path_str: str) -> str:
    """把仓库根相对路径或绝对路径换算成 frontend 相对路径。"""
    path = Path(path_str)
    if path.is_absolute():
        return str(path.relative_to(FRONTEND))
    try:
        return str(Path(path_str).relative_to("iacp/frontend"))
    except ValueError:
        # 不是前端文件（例如钩子被 --all-files 触发），原样返回让工具自己报错
        return path_str


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in TOOL_ARGS:
        print("用法: precommit_frontend.py <eslint|prettier> <文件...>", file=sys.stderr)
        return 2
    tool, files = argv[0], argv[1:]
    targets = [_to_frontend_relative(f) for f in files]
    npx = shutil.which("npx")
    if not npx:
        print("找不到 npx：请先在 iacp/frontend 下执行 npm ci", file=sys.stderr)
        return 2
    cmd = [npx, "--no-install", tool, *TOOL_ARGS[tool], *targets]
    print(f"[precommit] cd {FRONTEND} && {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=str(FRONTEND), check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
