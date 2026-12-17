"""ClamAV 病毒扫描（INSTREAM 协议，无第三方依赖）。

未配置 CLAMAV_HOST 时返回 skipped；配置后扫描失败即拒绝上传（fail-closed），
避免"扫描器挂了反而放行"的安全倒挂。

三个工程化补丁：

- **超时兜底**：socket 超时只约束单次读写，守护进程"接着连接但不回数据"
  时 recv 循环仍可能拖着请求；这里同时看总截止时间，并在协程层加
  ``asyncio.wait_for`` 上限。
- **熔断**：连续 N 次不可用后短时熔断，期间直接快速失败（仍然是拒绝上传），
  不再每次都等满超时——否则 ClamAV 挂掉会把上传接口一起拖死。
- **隔离区**：命中病毒的文件从原位置移入 quarantine 目录并写一份元信息，
  保留样本可供取证，而不是"报错后文件还留在 uploads 里"。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import threading
import time

# ── 熔断状态（扫描在线程池里跑，用锁保护） ────────────────────────
_LOCK = threading.Lock()
_STATE = {"failures": 0, "open_until": 0.0}


class VirusFound(RuntimeError):
    pass


class ScannerUnavailable(RuntimeError):
    pass


def _fail_threshold() -> int:
    try:
        return max(1, int(os.getenv("CLAMAV_FAIL_THRESHOLD", "3")))
    except ValueError:
        return 3


def _cooldown_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("CLAMAV_COOLDOWN_SECONDS", "30")))
    except ValueError:
        return 30.0


def breaker_open() -> bool:
    with _LOCK:
        return _STATE["open_until"] > time.monotonic()


def reset_breaker() -> None:
    """测试与运维（确认 ClamAV 恢复后）手动复位熔断。"""
    with _LOCK:
        _STATE["failures"] = 0
        _STATE["open_until"] = 0.0


def _record_failure() -> None:
    with _LOCK:
        _STATE["failures"] += 1
        if _STATE["failures"] >= _fail_threshold():
            _STATE["open_until"] = time.monotonic() + _cooldown_seconds()


def _record_success() -> None:
    with _LOCK:
        _STATE["failures"] = 0
        _STATE["open_until"] = 0.0


def _guard_breaker() -> None:
    if breaker_open():
        raise ScannerUnavailable("病毒扫描器处于熔断窗口，暂时拒绝上传")


def _recv_reply(sock, deadline: float) -> str:
    """读应答：长度不定、以 NUL 结尾；超总截止时间直接判不可用。"""
    reply = b""
    while True:
        if time.monotonic() > deadline:
            raise ScannerUnavailable("病毒扫描超时（总时长超限）")
        part = sock.recv(4096)
        if not part:
            break
        reply += part
        if reply.endswith(b"\0") or b"OK" in reply or b"FOUND" in reply:
            break
    return reply.decode(errors="replace").strip("\0\n ")


def _scan_sync(data: bytes) -> str:
    host = os.getenv("CLAMAV_HOST", "").strip()
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    if not host:
        return "skipped"
    _guard_breaker()
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    deadline = time.monotonic() + timeout
    try:
        with __import__("socket").create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(b"zINSTREAM\0")
            for offset in range(0, len(data), 8192):
                chunk = data[offset:offset + 8192]
                sock.sendall(struct.pack("!I", len(chunk)) + chunk)
            sock.sendall(struct.pack("!I", 0))
            text = _recv_reply(sock, deadline)
        if "FOUND" in text:
            raise VirusFound(text)
        if "OK" not in text:
            raise ScannerUnavailable(text or "空响应")
        _record_success()
        return "clean"
    except VirusFound:
        _record_success()  # 能返回结论说明链路是通的
        raise
    except ScannerUnavailable:
        _record_failure()
        raise
    except Exception as exc:
        _record_failure()
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc


async def scan_bytes(filename: str, data: bytes) -> str:
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_scan_sync, data), timeout=timeout + 5
        )
    except VirusFound:
        raise
    except ScannerUnavailable:
        raise
    except asyncio.TimeoutError as exc:
        _record_failure()
        raise ScannerUnavailable("病毒扫描超时（协程层）") from exc
    except Exception as exc:
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc


def _scan_file_sync(path) -> str:
    """流式扫描磁盘文件：分片读入内存，不把整个大文件加载进来。"""
    host = os.getenv("CLAMAV_HOST", "").strip()
    if not host:
        return "skipped"
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    _guard_breaker()
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    deadline = time.monotonic() + timeout
    try:
        with __import__("socket").create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(b"zINSTREAM\0")
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(8192)
                    if not chunk:
                        break
                    sock.sendall(struct.pack("!I", len(chunk)) + chunk)
            sock.sendall(struct.pack("!I", 0))
            text = _recv_reply(sock, deadline)
        if "FOUND" in text:
            raise VirusFound(text)
        if "OK" not in text:
            raise ScannerUnavailable(text or "空响应")
        _record_success()
        return "clean"
    except VirusFound:
        _record_success()
        raise
    except ScannerUnavailable:
        _record_failure()
        raise
    except Exception as exc:
        _record_failure()
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc


def quarantine_dir() -> str:
    """隔离区目录：显式配置 > uploads 根下的 quarantine。

    跟随 ``IACP_UPLOADS_ROOT`` 走，测试与容器挂载卷时自动落到同一块盘，
    不会把样本写进代码目录。
    """
    explicit = os.getenv("CLAMAV_QUARANTINE_DIR", "").strip()
    if explicit:
        return explicit
    try:
        from app.core.paths import uploads_root

        return str(uploads_root() / "quarantine")
    except Exception:  # pragma: no cover - 路径模块不可用时退回相对目录
        return os.path.join(os.path.dirname(__file__), "..", "..", "uploads", "quarantine")


def quarantine_file(path, signature: str = "") -> str:
    """把命中样本移入隔离区并写元信息，返回隔离后的路径。

    移动失败（跨盘/权限）时退化为复制后删除源文件；再失败则不改动原文件，
    只由调用方拒绝上传（fail-closed 仍然成立）。
    """
    target_dir = os.path.abspath(quarantine_dir())
    os.makedirs(target_dir, exist_ok=True)
    base = os.path.basename(str(path))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(target_dir, f"{stamp}-{base}")
    try:
        shutil.move(str(path), dest)
    except Exception:
        shutil.copy2(str(path), dest)
        try:
            os.remove(str(path))
        except OSError:
            pass
    try:
        with open(dest + ".json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "original_path": str(path),
                    "signature": signature,
                    "quarantined_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
    except OSError:
        pass
    return dest


async def scan_file(filename: str, path) -> str:
    """扫描磁盘上的文件（大文件分片流式传输，不整读内存）。

    命中病毒时先把文件移入隔离区再抛 ``VirusFound``：调用方只负责拒绝上传，
    样本不会再留在业务目录里。
    """
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_scan_file_sync, path), timeout=timeout + 5
        )
    except VirusFound as exc:
        try:
            quarantine_file(path, signature=str(exc))
        except Exception as move_exc:  # 隔离失败不能让原始异常被覆盖
            raise VirusFound(f"{exc}（隔离失败: {move_exc}）") from exc
        raise
    except ScannerUnavailable:
        raise
    except asyncio.TimeoutError as exc:
        _record_failure()
        raise ScannerUnavailable("病毒扫描超时（协程层）") from exc
    except Exception as exc:
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc
