"""node 系命令的进程/线程上限回归。

Linux 的 ``RLIMIT_NPROC`` 数的是**同一 uid 下的线程总数**，不是单个子进程的配额。
按默认 ``sandbox_max_processes=16`` 设置时，node 在启动阶段创建 libuv 线程池就会
``Assertion failed: (0) == (uv_thread_create(...))`` 直接 abort（退出码 -6），
于是所有 JS/TS 项目的类型检查在 Linux 上被判失败，Windows 的 Job Object 不数线程，
本地永远复现不出来。这里锁住"node 命令拿到下限、其他命令沿用配置"这条边界。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from app.config import settings
from app.core import sandbox


class _SpyLimiter:
    """只记录构造参数的替身，不真的建 Job Object / setrlimit。"""

    seen: list[dict] = []

    def __init__(self, **kwargs) -> None:
        _SpyLimiter.seen.append(kwargs)

    def create_job(self) -> bool:
        return False

    def close(self) -> None:
        pass


def _capture(monkeypatch, args: list[str]) -> dict:
    _SpyLimiter.seen = []
    monkeypatch.setattr(sandbox, "ProcessLimiter", _SpyLimiter)
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    asyncio.run(sandbox._run_cmd(args, cwd=Path.cwd(), timeout=30, limited=True))
    assert _SpyLimiter.seen, "limited=True 时必须构造资源限制器"
    return _SpyLimiter.seen[-1]


def test_node_command_gets_process_floor(monkeypatch):
    got = _capture(monkeypatch, ["node", "--version"])
    assert got["max_processes"] == max(
        settings.sandbox_max_processes, sandbox._NODE_NPROC_FLOOR
    )
    assert got["max_processes"] >= 512
    # node 不能设地址空间上限（V8 预留虚拟地址），这条与进程数无关但同属一类平台坑
    assert got["limit_address_space"] is False


def test_node_floor_applies_to_absolute_path(monkeypatch):
    got = _capture(monkeypatch, ["/usr/local/bin/node", "-e", "0"])
    assert got["max_processes"] >= 512


def test_python_command_keeps_configured_limit(monkeypatch):
    got = _capture(monkeypatch, [sys.executable, "-c", "pass"])
    assert got["max_processes"] == settings.sandbox_max_processes
    assert got["limit_address_space"] is True
