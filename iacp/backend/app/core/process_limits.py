"""沙箱子进程的 OS 级资源限制。

之前"沙箱"只有白名单环境变量 + 临时目录 + 超时，而且超时时 `proc.kill()`
只杀直接子进程：生成的代码只要 `subprocess.Popen` 起一个孙进程，就能在验证
结束后继续跑。这里补上真正的 OS 机制：

- Windows：Job Object。限制内存、CPU 时间、进程数；开启 KILL_ON_JOB_CLOSE，
  超时时 `TerminateJobObject` 连整个进程树一起杀掉。
- Unix：preexec_fn + setrlimit（RLIMIT_CPU / RLIMIT_AS / RLIMIT_NPROC）。

**边界（不要自欺）**：这些限制管的是 CPU、内存、进程数和进程树回收，
**不隔离网络，也不隔离文件系统**。生成代码仍然能读同账号可读的文件、
发网络请求。真正的网络/文件隔离需要容器、Windows Sandbox 或独立低权限账号，
不是应用层 ctypes 能做到的。因此执行生成代码依然默认关闭，开启时这里只是
把损失控制在"跑不飞、杀得干净"，不等于安全沙箱。
"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

from loguru import logger

from app.core.observability import log_swallowed

# JobObjectExtendedLimitInformation
_JOB_EXTENDED_LIMIT = 9
_JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_LIMIT_FAILED_MARK = "[SANDBOX_LIMIT_FAILED]"


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.POINTER(ctypes.c_void_p)),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", wintypes.ULARGE_INTEGER),
        ("WriteOperationCount", wintypes.ULARGE_INTEGER),
        ("OtherOperationCount", wintypes.ULARGE_INTEGER),
        ("ReadTransferCount", wintypes.ULARGE_INTEGER),
        ("WriteTransferCount", wintypes.ULARGE_INTEGER),
        ("OtherTransferCount", wintypes.ULARGE_INTEGER),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _process_handle(proc):
    """取 Windows 子进程的内核句柄。

    Python 3.12 的 asyncio 子进程对象**没有** ``_handle`` 属性：Proactor 事件循环
    把真正的 ``_winapi`` 句柄藏在 ``transport._proc._handle`` 里。历史实现只读
    ``proc._handle``，于是 Windows 上 ``AssignProcessToJobObject`` 一次都没成功过——
    默认模式下永远落 ``[SANDBOX_LIMIT_FAILED]`` 降级，严格模式下则永远拒绝执行。
    这里按"新位置 → 旧位置 → transport 公开接口"依次兜底，取不到才返回 None。
    """
    handle = getattr(proc, "_handle", None)
    if handle is not None:
        return handle
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return None
    inner = getattr(transport, "_proc", None)
    handle = getattr(inner, "_handle", None)
    if handle is not None:
        return handle
    try:  # 兜底：部分实现把 Popen 暴露成 transport 的 extra info
        return transport.get_extra_info("subprocess")
    except Exception:  # pragma: no cover - 非 Windows 实现没有该接口
        return None


class ProcessLimiter:
    """一次子进程执行的资源限制器。用完必须 close()。"""

    def __init__(
        self,
        memory_mb: int = 512,
        cpu_seconds: int = 90,
        max_processes: int = 16,
        limit_address_space: bool = True,
    ) -> None:
        self.memory_bytes = max(64, memory_mb) * 1024 * 1024
        self.cpu_seconds = max(5, cpu_seconds)
        self.max_processes = max(2, max_processes)
        # RLIMIT_AS 限制的是虚拟地址空间，而 Node/V8 在启动时就为指针压缩
        # cage 预留数 GB 虚拟地址（并不提交内存）。按 512MB 设 RLIMIT_AS 时
        # node 会直接 "Fatal process OOM in Failed to reserve virtual memory
        # for CodeRange" 退出。这类运行时改用堆上限（NODE_OPTIONS）约束，
        # 地址空间上限关闭，CPU 时间/进程数限制保持不变。
        self.limit_address_space = limit_address_space
        self._job = None
        self._kernel32 = None

    # ── Unix：setrlimit ──────────────────────────────────────────────
    def preexec_fn(self):
        """返回给 asyncio.create_subprocess_exec 的 preexec_fn。"""
        def _apply() -> None:
            try:
                import resource

                resource.setrlimit(
                    resource.RLIMIT_CPU, (self.cpu_seconds, self.cpu_seconds + 1)
                )
                if self.limit_address_space:
                    resource.setrlimit(
                        resource.RLIMIT_AS, (self.memory_bytes, self.memory_bytes)
                    )
                try:
                    resource.setrlimit(
                        resource.RLIMIT_NPROC,
                        (self.max_processes, self.max_processes),
                    )
                except (ValueError, OSError):
                    pass  # 某些平台不允许改 NPROC
            except Exception as exc:  # pragma: no cover - 平台相关
                logger.debug(f"[Sandbox] Unix 资源限制未生效: {exc}")

        return _apply

    # ── Windows：Job Object ──────────────────────────────────────────
    def _windows_api(self):
        if self._kernel32 is not None:
            return self._kernel32
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD
        ]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32 = kernel32
        return kernel32

    def create_job(self) -> bool:
        """在启动子进程前调用。失败返回 False（调用方记 degraded）。"""
        if sys.platform != "win32":
            return True  # Unix 走 preexec_fn
        try:
            k32 = self._windows_api()
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            self._job = job
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                _JOB_OBJECT_LIMIT_PROCESS_TIME
                | _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
                | _JOB_OBJECT_LIMIT_JOB_MEMORY
                | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            # PerProcessUserTimeLimit 单位是 100 纳秒
            info.BasicLimitInformation.PerProcessUserTimeLimit = (
                self.cpu_seconds * 10_000_000
            )
            info.BasicLimitInformation.ActiveProcessLimit = self.max_processes
            info.ProcessMemoryLimit = self.memory_bytes
            info.JobMemoryLimit = self.memory_bytes * 2
            ok = k32.SetInformationJobObject(
                job,
                _JOB_EXTENDED_LIMIT,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
            return True
        except Exception as exc:
            logger.warning(f"[Sandbox] 创建 Job Object 失败: {exc}")
            self._job = None
            return False

    def attach(self, proc) -> bool:
        """把刚启动的进程挂进 job；必须在它创建子进程之前调用。"""
        if sys.platform != "win32" or self._job is None:
            return self._job is None  # Unix/未建 job 时由 preexec_fn 负责
        handle = _process_handle(proc)
        if handle is None:
            return False
        try:
            k32 = self._windows_api()
            if not k32.AssignProcessToJobObject(self._job, int(handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            return True
        except Exception as exc:
            logger.warning(f"[Sandbox] 进程加入 Job Object 失败: {exc}")
            return False

    def terminate_tree(self, proc) -> None:
        """杀掉整个进程树（不是只杀直接子进程）。"""
        if sys.platform == "win32" and self._job is not None:
            try:
                k32 = self._windows_api()
                k32.TerminateJobObject(self._job, 1)
                return
            except Exception as exc:
                logger.warning(f"[Sandbox] TerminateJobObject 失败: {exc}")
        try:
            proc.kill()
        except ProcessLookupError:
            pass

    def close(self) -> None:
        if self._job is not None:
            try:
                self._windows_api().CloseHandle(self._job)
            except Exception as exc:
                log_swallowed(__name__, "close", exc, level="warning")
            self._job = None


def limit_failed_marker(reason: str) -> str:
    """在子进程 stderr 里留下"资源限制未生效"的标记，供验证阶段如实降级。"""
    return f"{_LIMIT_FAILED_MARK} {reason}"


def has_limit_failure(stderr: str) -> bool:
    return _LIMIT_FAILED_MARK in (stderr or "")


def supported() -> bool:
    """当前平台能否施加 OS 级限制。"""
    return sys.platform == "win32" or hasattr(os, "setrlimit")
