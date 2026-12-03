"""ClamAV 病毒扫描（INSTREAM 协议，无第三方依赖）。

未配置 CLAMAV_HOST 时返回 skipped；配置后扫描失败即拒绝上传（fail-closed），
避免“扫描器挂了反而放行”的安全倒挂。
"""
from __future__ import annotations

import asyncio
import os
import struct


class VirusFound(RuntimeError):
    pass


class ScannerUnavailable(RuntimeError):
    pass


def _scan_sync(data: bytes) -> str:
    host = os.getenv("CLAMAV_HOST", "").strip()
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    if not host:
        return "skipped"
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    with __import__("socket").create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(b"zINSTREAM\0")
        for offset in range(0, len(data), 8192):
            chunk = data[offset:offset + 8192]
            sock.sendall(struct.pack("!I", len(chunk)) + chunk)
        sock.sendall(struct.pack("!I", 0))
        reply = b""
        while True:
            part = sock.recv(4096)
            if not part:
                break
            reply += part
            if reply.endswith(b"\0") or b"OK" in reply or b"FOUND" in reply:
                break
    text = reply.decode(errors="replace").strip("\0\n ")
    if "FOUND" in text:
        raise VirusFound(text)
    if "OK" not in text:
        raise ScannerUnavailable(text or "空响应")
    return "clean"


async def scan_bytes(filename: str, data: bytes) -> str:
    try:
        return await asyncio.to_thread(_scan_sync, data)
    except VirusFound:
        raise
    except Exception as exc:
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc


def _scan_file_sync(path) -> str:
    """流式扫描磁盘文件：分片读入内存，不把整个大文件加载进来。"""
    host = os.getenv("CLAMAV_HOST", "").strip()
    if not host:
        return "skipped"
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    timeout = float(os.getenv("CLAMAV_TIMEOUT", "10"))
    with __import__("socket").create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(b"zINSTREAM\0")
        with open(path, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                sock.sendall(struct.pack("!I", len(chunk)) + chunk)
        sock.sendall(struct.pack("!I", 0))
        reply = b""
        while True:
            part = sock.recv(4096)
            if not part:
                break
            reply += part
            if reply.endswith(b"\0") or b"OK" in reply or b"FOUND" in reply:
                break
    text = reply.decode(errors="replace").strip("\0\n ")
    if "FOUND" in text:
        raise VirusFound(text)
    if "OK" not in text:
        raise ScannerUnavailable(text or "空响应")
    return "clean"


async def scan_file(filename: str, path) -> str:
    """扫描磁盘上的文件（大文件分片流式传输，不整读内存）。"""
    try:
        return await asyncio.to_thread(_scan_file_sync, path)
    except VirusFound:
        raise
    except Exception as exc:
        raise ScannerUnavailable(f"病毒扫描不可用: {exc}") from exc
