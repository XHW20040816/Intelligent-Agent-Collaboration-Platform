"""Worker 通用生命周期：信号处理、日志、优雅退出。"""
from __future__ import annotations

import asyncio
import signal
from collections.abc import Awaitable, Callable

from loguru import logger

from app.config import settings


def install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            # Windows 主线程外不支持 add_signal_handler
            try:
                signal.signal(sig, lambda *_: stop.set())
            except Exception:
                pass


async def run_worker(kind: str, body: Callable[[asyncio.Event], Awaitable[None]]) -> None:
    """运行一个 Worker 主循环，直到收到停止信号或异常退出。"""
    stop = asyncio.Event()
    install_stop_handlers(stop)
    logger.info(
        f"[Worker] {kind} 启动（pid={__import__('os').getpid()}，"
        f"mode={settings.execution_mode}，bus={settings.event_bus}）"
    )
    try:
        await body(stop)
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[Worker] {kind} 异常退出: {exc}")
        raise
    finally:
        logger.info(f"[Worker] {kind} 已停止")
