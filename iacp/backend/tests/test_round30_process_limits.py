"""沙箱没有 OS 级资源限制，超时只杀父进程。

- Windows 用 Job Object 限制 CPU / 内存 / 进程数，KILL_ON_JOB_CLOSE 保证
  进程树被回收；Unix 用 setrlimit。
- 拿不到 Job Object 时（父进程已在 Job 中，CI/托管环境常见）默认降级执行
  但如实标记；sandbox_require_limits=True 时拒绝执行生成代码。
- 明确边界：这些机制不隔离网络与文件系统，验证结果里要写清楚。
"""
from __future__ import annotations

import ctypes
import sys

import pytest

from app.config import settings
from app.core import process_limits as pl
from app.core import sandbox as sandbox_mod
from app.core.process_limits import (
    ProcessLimiter,
    has_limit_failure,
    limit_failed_marker,
)


def test_limit_failure_marker_roundtrip():
    marker = limit_failed_marker("进程未能加入 Job Object")
    assert has_limit_failure(marker)
    assert "进程未能加入 Job Object" in marker
    assert not has_limit_failure("普通 stderr 输出")


def test_windows_structures_have_expected_layout():
    """结构体定义错误会让 SetInformationJobObject 静默失败，这里先守住布局。"""
    assert ctypes.sizeof(pl._JOBOBJECT_BASIC_LIMIT_INFORMATION) > 0
    assert ctypes.sizeof(pl._IO_COUNTERS) > 0
    info = pl._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    assert hasattr(info.BasicLimitInformation, "LimitFlags")
    assert hasattr(info, "ProcessMemoryLimit")


def test_limits_have_sane_minimums():
    limiter = ProcessLimiter(memory_mb=0, cpu_seconds=0, max_processes=0)
    assert limiter.memory_bytes >= 64 * 1024 * 1024
    assert limiter.cpu_seconds >= 5
    assert limiter.max_processes >= 2


@pytest.fixture
def failing_attach(monkeypatch):
    """模拟父 Job 不允许嵌套：create_job 成功，attach 失败。"""
    created: dict = {}

    class _FakeLimiter:
        def __init__(self, *args, **kwargs):
            created["instance"] = self
            self.terminated = False
            self.closed = False

        def create_job(self):
            return True

        def attach(self, proc):
            return False

        def terminate_tree(self, proc):
            self.terminated = True
            try:
                proc.kill()
            except Exception:
                pass

        def close(self):
            self.closed = True

        def preexec_fn(self):
            return lambda: None

    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", _FakeLimiter)
    return created


@pytest.mark.skipif(
    sys.platform != "win32", reason="Job Object 附加失败只在 Windows 路径发生"
)
@pytest.mark.asyncio
async def test_strict_mode_refuses_to_execute(failing_attach, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    code, out, err = await sandbox_mod._run_cmd(
        [sys.executable, "-c", "print('SHOULD_NOT_RUN')"],
        cwd=tmp_path,
        timeout=10,
        limited=True,
    )
    assert code == 126
    assert has_limit_failure(err)
    assert "SHOULD_NOT_RUN" not in out
    assert failing_attach["instance"].terminated is True


@pytest.mark.skipif(
    sys.platform != "win32", reason="Job Object 附加失败只在 Windows 路径发生"
)
@pytest.mark.asyncio
async def test_default_mode_degrades_but_reports_it(failing_attach, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    code, out, err = await sandbox_mod._run_cmd(
        [sys.executable, "-c", "print('EXECUTED')"],
        cwd=tmp_path,
        timeout=10,
        limited=True,
    )
    assert code == 0
    assert "EXECUTED" in out
    assert has_limit_failure(err)
    assert failing_attach["instance"].closed is True


@pytest.mark.asyncio
async def test_no_limits_when_not_requested(monkeypatch, tmp_path):
    """编译阶段不传 limited=True，行为必须与之前完全一致。"""
    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", None)
    code, out, err = await sandbox_mod._run_cmd(
        [sys.executable, "-c", "print('OK')"], cwd=tmp_path, timeout=10
    )
    assert code == 0 and "OK" in out and not has_limit_failure(err)


@pytest.mark.asyncio
async def test_run_stage_warns_about_network_and_filesystem(monkeypatch, tmp_path):
    """结论里必须写明：OS 限制不隔离网络与文件系统。"""
    from app.core.sandbox import _run_node_probe

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return 124, "", ""

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    (tmp_path / "server.js").write_text("require('http').createServer().listen(3000);\n")
    stage = await _run_node_probe(tmp_path, "server.js", 3)
    assert any("不隔离网络" in w for w in stage.warnings)


def test_process_handle_reads_python312_transport_location():
    """回归：Python 3.12 的 asyncio 子进程没有 ``_handle``。

    Proactor 把句柄放在 ``transport._proc._handle``；历史实现只读
    ``proc._handle``，导致 Windows 上 AssignProcessToJobObject 一次都没成功，
    严格模式永远拒绝执行。这里把"新位置也要能取到"钉住。
    """

    class _Inner:
        _handle = 4242

    class _Transport:
        _proc = _Inner()

    class _Proc:
        _transport = _Transport()

    assert pl._process_handle(_Proc()) == 4242


def test_process_handle_prefers_direct_attribute():
    class _Proc:
        _handle = 7

    assert pl._process_handle(_Proc()) == 7


def test_process_handle_returns_none_without_any_handle():
    """取不到句柄时返回 None，由 attach 返回 False、调用方如实降级。"""
    assert pl._process_handle(object()) is None
