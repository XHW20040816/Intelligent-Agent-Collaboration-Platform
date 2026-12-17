"""`sandbox` 的 probe 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import sys
from pathlib import Path

from app.config import settings
from app.core import container
from app.core.process_limits import (
    has_limit_failure,
)

from . import constants, python_tests, results, runtime, workspace


def _pick_entries(root: Path, entry_points: list[str] | None) -> list[str]:
    """入口候选：规划声明的入口 + 常见约定路径 + 常见约定文件名。"""
    candidates: list[str] = []
    for item in entry_points or []:
        rel = str(item).replace("\\", "/").lstrip("/")
        if rel and (root / rel).is_file():
            candidates.append(rel)
    # 只扫根目录会漏掉最常见的 FastAPI 布局（app/main.py / src/main.py）：
    # 规划没给 entry_points 时，run 阶段会一个候选都找不到，于是"启动验证"
    # 悄悄变成什么都不做。补上约定俗成的一层子目录。
    for prefix in ("", "app/", "src/", "backend/", "server/", "api/", "web/"):
        for name in ("main.py", "app.py", "run.py", "server.py", "manage.py"):
            rel = f"{prefix}{name}"
            if (root / rel).is_file() and rel not in candidates:
                candidates.append(rel)
    # 去掉 __init__.py（导入它没有意义）
    return [c for c in candidates if not c.endswith("__init__.py")][:3]


def _read_entry_text(root: Path, entry: str) -> str:
    try:
        return (root / entry).read_text(encoding="utf-8", errors="replace")[:200_000]
    except OSError:
        return ""


def _find_service_file(root: Path, entries: list[str]) -> str:
    """找一个"看起来是服务"的 Python 文件，用于在没跑启动验证时如实提示。

    先看入口候选；没有入口再扫前若干个 .py（上限 80，避免大项目把验证拖慢）。
    """
    for entry in entries:
        if constants._SERVICE_FRAME_RE.search(_read_entry_text(root, entry)):
            return entry
    scanned = 0
    for rel in workspace._iter_rel_paths(root):
        if not rel.endswith(".py"):
            continue
        scanned += 1
        if scanned > 80:
            break
        if constants._SERVICE_FRAME_RE.search(_read_entry_text(root, rel)):
            return rel
    return ""


async def _run_probe(
    root: Path, entry: str, timeout: int, deps_dir: str = ""
) -> results.StageResult:
    """真正启动入口，判断它是"在提供服务"还是"跑完就退"。

    三种判定（不再拿 returncode=0 当成启动成功）：

    - 超时仍存活（124）        → 服务起来了
    - 提前退出且入口有启动动作 → 失败：声明要起服务，却立刻退出了
    - 提前退出且入口无启动动作 → degraded：只证明"能导入"，没验证"能提供服务"
    - 非 0 退出               → 失败；端口被占用属环境问题，记为 degraded
    """
    stage = results.StageResult("run", True)
    source = _read_entry_text(root, entry)
    declares_service = bool(constants._SERVICE_FRAME_RE.search(source))
    has_launch = bool(constants._SERVER_LAUNCH_RE.search(source))

    code, out, err, iso_note = await runtime._execute_generated(
        root, "python",
        [sys.executable, entry],
        ["python3", entry],
        timeout,
        env_extra={"PYTHONPATH": python_tests._pythonpath(root, deps_dir), "PYTHONUNBUFFERED": "1"},
    )
    stage.warnings.append(iso_note)
    if iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note
    combined = (err or "") + "\n" + (out or "")
    if err.startswith(container.ISOLATION_REFUSAL_MARK) or (
        has_limit_failure(err) and settings.sandbox_require_limits
    ):
        stage.ok = False
        stage.errors.append(err.strip().splitlines()[0])
        return stage
    if has_limit_failure(err):
        stage.degraded = "沙箱 OS 级资源限制未生效，本次执行没有 CPU/内存/进程数上限"

    if code == 124:
        # 超时被杀 = 进程一直在跑，视为启动成功
        return stage

    if constants._PORT_IN_USE_RE.search(combined):
        # 端口被占用不是生成代码的错（本机已有服务在跑），不能判成"项目坏了"，
        # 但也不能说"启动成功"——这一轮确实没验到。
        stage.degraded = f"入口 {entry} 启动时端口被占用，未能完成启动验证"
        return stage

    if code != 0:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 启动后退出（code={code}）: {workspace._truncate(combined, 1500)}"
        )
        return stage

    if not declares_service:
        # 本来就不是服务：跑完退出是正常行为，这一轮确实验证了它能跑
        return stage

    # code == 0：进程正常退出，但它声明要起服务，说明启动根本没发生。
    if has_launch:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 声明了启动动作，但进程在 {timeout}s 内直接退出"
            "（服务没有开始监听）。常见原因：启动调用写在 `if __name__ == \"__main__\"` "
            "之外却没被执行、或启动后立刻走到退出分支"
        )
        return stage

    # 仍然 ok：这不是"项目坏了"，只是"这一项没验到"。degraded 会一路汇总到
    # 项目结论，避免页面把"能导入"写成"验证通过"。
    stage.degraded = (
        f"入口 {entry} 没有服务启动块（未调用 uvicorn.run/app.run/listen 等），"
        "只能确认可以被导入，未能验证服务能否启动"
    )
    return stage
