"""`sandbox` 的 workspace 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from loguru import logger

from . import constants


def _guess_language(files: dict[str, str] | list[str]) -> str:
    """按扩展名投票判断主语言。"""
    names = files.keys() if isinstance(files, dict) else files
    counts: dict[str, int] = {}
    ext_map = {
        ".py": "python",
        ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
        ".ts": "typescript", ".tsx": "typescript",
        ".jsx": "javascript",
    }
    for name in names:
        ext = Path(str(name)).suffix.lower()
        lang = ext_map.get(ext)
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    if not counts:
        return "unknown"
    return max(counts, key=counts.get)  # type: ignore[arg-type]


def _truncate(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（输出已截断）"


def _copy_tree_for_sandbox(src: Path, dst: Path, max_files: int = 400) -> int:
    """把项目复制进临时目录，跳过依赖/缓存目录。返回复制的文件数。"""
    copied = 0
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in constants._SKIP_DIRS]
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for name in names:
            if name.endswith((".pyc", ".tmp")):
                continue
            source = Path(root, name)
            try:
                if source.stat().st_size > 2 * 1024 * 1024:
                    continue
            except OSError:
                continue
            try:
                shutil.copy2(source, target_root / name)
                copied += 1
            except OSError as exc:
                logger.debug(f"[Sandbox] 跳过 {source}: {exc}")
            if copied >= max_files:
                return copied
    return copied


def _copy_tree_for_container_ctx(src: Path, dst: Path, max_files: int = 800) -> int:
    """为 docker build 准备上下文：排除 node_modules（镜像里用 npm 自己装），
    但保留 dist/build 等产物目录。"""
    copied = 0
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in constants._CONTAINER_SKIP_DIRS]
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for name in names:
            if name.endswith((".pyc", ".tmp", ".log")):
                continue
            source = Path(root, name)
            try:
                if source.stat().st_size > 8 * 1024 * 1024:
                    continue
            except OSError:
                continue
            try:
                shutil.copy2(source, target_root / name)
                copied += 1
            except OSError as exc:
                logger.debug(f"[Container] 跳过 {source}: {exc}")
            if copied >= max_files:
                return copied
    return copied


def _sandbox_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造沙箱子进程的最小环境变量（白名单，不是全量继承）。"""
    env = {k: os.environ[k] for k in constants._ENV_ALLOWLIST if k in os.environ}
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONNOUSERSITE": "1",
            # 生成代码可以用它判断"我在沙箱里"，从而不做危险初始化（可选约定）
            "IACP_SANDBOX": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


def _is_node_command(args: list[str]) -> bool:
    exe = str(args[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
    return exe in constants._NODE_BINARIES or exe.startswith("node")


def _iter_rel_paths(root: Path) -> list[str]:
    out: list[str] = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in constants._SKIP_DIRS]
        for name in names:
            out.append(str(Path(base, name).relative_to(root)).replace("\\", "/"))
    return out
