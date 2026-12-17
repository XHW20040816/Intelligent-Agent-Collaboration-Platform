"""`sandbox` 的 runtime 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from app.config import settings
from app.core import container
from app.core.observability import log_swallowed
from app.core.process_limits import (
    ProcessLimiter,
    limit_failed_marker,
)

from . import constants, workspace


async def _run_cmd(
    args: list[str],
    cwd: Path,
    timeout: int,
    env_extra: dict[str, str] | None = None,
    *,
    limited: bool = False,
) -> tuple[int, str, str]:
    """跑一个子进程，返回 (returncode, stdout, stderr)。

    limited=True 时施加 OS 级资源限制（CPU/内存/进程数），并在超时时杀掉
    整个进程树——`proc.kill()` 只杀直接子进程，孙进程会变成孤儿继续跑。
    限制未能生效时在 stderr 留标记，由调用方如实记 degraded。
    """
    node_cmd = workspace._is_node_command(args)
    if node_cmd:
        # 堆上限取配置内存的一半（至少 128MB、至多 512MB）：既保留内存约束，
        # 又不让 node 因为虚拟地址预留直接起不来。
        heap_mb = max(128, min(settings.sandbox_memory_mb // 2, 512))
        existing = (env_extra or {}).get("NODE_OPTIONS", "")
        env_extra = {
            **(env_extra or {}),
            "NODE_OPTIONS": f"{existing} --max-old-space-size={heap_mb}".strip(),
        }
    env = workspace._sandbox_env(env_extra)
    limiter: ProcessLimiter | None = None
    limit_failure = ""
    kwargs: dict = {}
    if limited:
        limiter = ProcessLimiter(
            memory_mb=settings.sandbox_memory_mb,
            cpu_seconds=settings.sandbox_cpu_limit_seconds,
            max_processes=(
                max(settings.sandbox_max_processes, constants._NODE_NPROC_FLOOR)
                if node_cmd
                else settings.sandbox_max_processes
            ),
            limit_address_space=not node_cmd,
        )
        if not limiter.create_job():
            # 常见于父进程已在一个 Windows Job 里（CI / 托管运行环境）。
            # 严格模式必须在这里就拒绝：过去这里只记了 failure 却继续 spawn，
            # 结果是"声明要求限制、实际无限制地执行了生成代码"。
            limit_failure = "创建 Job Object 失败"
            if settings.sandbox_require_limits:
                limiter.close()
                return 126, "", limit_failed_marker(limit_failure + "，已拒绝执行")
            limiter.close()
            limiter = None
        elif sys.platform != "win32":  # pragma: no cover - 仅 Linux/macOS 分支
            kwargs["preexec_fn"] = limiter.preexec_fn()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
            **kwargs,
        )
    except FileNotFoundError:
        if limiter:
            limiter.close()
        return 127, "", f"命令不存在: {args[0]}"
    except OSError as exc:
        if limiter:
            limiter.close()
        return 126, "", f"无法启动命令: {exc}"

    if limiter is not None and sys.platform == "win32":
        if not limiter.attach(proc):
            # 父 Job 不允许嵌套时无法挂靠。默认继续执行并标记，
            # 严格模式下终止进程树，绝不允许"无限制地执行生成代码"。
            limit_failure = "进程未能加入 Job Object"
            if settings.sandbox_require_limits:
                # TerminateJobObject 只能杀 job 里的进程；没挂进去时它什么也
                # 不会做。必须再直接 kill 一次子进程，否则下面的 wait() 会
                # 一直等到生成代码自己退出（长任务就是无限等待）。
                limiter.terminate_tree(proc)
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except Exception as exc:
                    log_swallowed(__name__, "_run_cmd", exc, level="warning")
                limiter.close()
                return 126, "", limit_failed_marker(limit_failure + "，已终止")

    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        # 关键：不能只 proc.kill()——生成代码 fork/spawn 的孙进程会留下来。
        if limiter is not None:
            limiter.terminate_tree(proc)
        # 但反过来也不成立：attach 失败时进程根本不在 job 里，
        # TerminateJobObject 杀不到它，超时就会退化成"等它自己结束"。
        # 两条路都走，并给 wait 加硬上限。
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception as exc:
            log_swallowed(__name__, "_run_cmd", exc, level="warning")
        finally:
            if limiter is not None:
                limiter.close()
        return 124, "", f"执行超时（>{timeout}s）"
    finally:
        if limiter is not None:
            limiter.close()

    err_text = err.decode("utf-8", errors="replace")
    if limit_failure:
        err_text = limit_failed_marker(limit_failure) + "\n" + err_text
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace"),
        err_text,
    )


async def _execute_generated(
    root: Path,
    language: str,
    host_args: list[str],
    container_args: list[str],
    timeout: int,
    env_extra: dict[str, str] | None = None,
    build_context: Path | None = None,
) -> tuple[int, str, str, str]:
    """执行生成代码的统一入口：优先容器隔离，回退主机进程限制。

    返回 (code, out, err, isolation_note)。note 永远非空，调用方要把它写进
    stage.warnings（它是"这次执行的环境"的如实描述）：
    - 容器模式：无网络（--network none）、代码在镜像内（不挂载宿主目录）
    - 主机模式 / 容器回退：只限制 CPU/内存/进程数，无网络与文件系统隔离，
      此时 note 还会作为 degraded 原因，阻止结论写成"验证通过"。
    容器不可用时 err 里可能带 [SANDBOX_ISOLATION_UNAVAILABLE] 标记
    （SANDBOX_DOCKER_ISOLATION=on 的 fail-closed 行为）。

    build_context：docker build 的上下文目录，缺省用 root。Node 项目必须传
    一个不含 node_modules 的副本，否则 host 的 Windows 依赖会被 COPY 进
    Linux 镜像，覆盖掉 npm 刚装好的那一份。
    """
    mode = container.isolation_mode()
    if mode != "off":
        tag, build_note = await container.ensure_image(
            language, build_context or root, settings.sandbox_docker_build_timeout
        )
        if tag:
            cenv = {
                k: v for k, v in (env_extra or {}).items()
                if k != "PYTHONPATH"  # 容器内路径是 /work，主机路径无意义
            }
            code, out, err = await container.run_in_container(
                tag, container_args, timeout=timeout, env_extra=cenv
            )
            note = (
                "在 Docker 容器内执行：无网络（--network none），"
                "代码打包在镜像内、不挂载宿主目录，容器资源由运行时限制"
            )
            return code, out, err, note
        if mode == "on":
            # 严格模式：拿不到容器就不执行生成代码
            return (
                126, "",
                f"{container.ISOLATION_REFUSAL_MARK} 容器隔离不可用"
                f"（{build_note}），已拒绝执行（SANDBOX_DOCKER_ISOLATION=on）",
                "容器隔离不可用，已拒绝执行",
            )
        # auto：回退主机，但要如实说明降级
        code, out, err = await _run_cmd(
            host_args, cwd=root, timeout=timeout,
            env_extra=env_extra, limited=True,
        )
        note = (
            f"容器隔离不可用（{build_note}），回退主机执行："
            "只限制 CPU/内存/进程数，无网络与文件系统隔离"
        )
        return code, out, err, note

    code, out, err = await _run_cmd(
        host_args, cwd=root, timeout=timeout,
        env_extra=env_extra, limited=True,
    )
    return (
        code, out, err,
        "沙箱只限制 CPU/内存/进程数，不隔离网络与文件系统",
    )
