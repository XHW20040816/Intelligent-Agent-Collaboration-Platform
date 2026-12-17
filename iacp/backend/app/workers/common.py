"""Worker 通用生命周期：信号处理、心跳、日志、优雅退出。"""
from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from loguru import logger

from app.config import settings
from app.core import consumer_health
from app.core.instance import install_log_context, instance_id
from app.core.observability import log_swallowed
from app.core.runtime_requirements import assert_runtime_ready

# 心跳间隔与探针过期阈值（scripts/worker_healthcheck.py 读取同一组环境变量）
HEARTBEAT_INTERVAL_SECONDS = 5.0
# 容器内约定路径，由 WORKER_HEALTH_FILE 覆盖；不是宿主机临时文件
DEFAULT_HEALTH_FILE = "/tmp/iacp-worker.health"  # nosec B108


def heartbeat_path() -> Path:
    return Path(os.environ.get("WORKER_HEALTH_FILE", DEFAULT_HEALTH_FILE))


def touch_heartbeat() -> None:
    """刷新心跳文件。由事件循环内的协程调用，写失败不阻塞主循环。

    文件内容两行：第一行时间（探针主要看 mtime），第二行是订阅状态
    ``consumers=alive/total``。两种"假活"要分开看：
    - 事件循环被阻塞 → mtime 不再前进；
    - 循环正常但消费者从未入组 → mtime 正常、consumers=0/N。
    只写时间戳的话，后者会被判为就绪（首次 CI 的 Kafka 场景即是）。
    """
    path = heartbeat_path()
    alive, total = consumer_health.snapshot()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"{time.time():.3f}\nconsumers={alive}/{total}\n",
            encoding="utf-8",
        )
    except OSError as exc:  # pragma: no cover - 只读根文件系统等异常环境
        logger.debug(f"[Worker] 心跳写入失败（{path}）: {exc}")


async def _heartbeat_loop(stop: asyncio.Event) -> None:
    """周期性刷新心跳。

    探针读的是这个文件的 mtime：事件循环被同步调用、锁等待或死循环阻塞时，
    本协程无法被调度，心跳随之停止，readiness 判定副本不可用；
    而 ``kill -0 1`` 在这种场景下依然通过，无法反映"进程活着但不干活"。
    """
    while not stop.is_set():
        touch_heartbeat()
        try:
            await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass


def install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            # Windows 主线程外不支持 add_signal_handler
            try:
                signal.signal(sig, lambda *_: stop.set())
            except Exception as exc:
                log_swallowed(__name__, "install_stop_handlers", exc, level="warning")


async def run_worker(kind: str, body: Callable[[asyncio.Event], Awaitable[None]]) -> None:
    """运行一个 Worker 主循环，直到收到停止信号或异常退出。

    启动先过运行期依赖契约（与 API 进程同一份 `assert_runtime_ready`）：配置选中的
    后端缺依赖就在启动期报错退出，不再"进程照常心跳、第一单任务才炸"。
    """
    install_log_context()
    assert_runtime_ready()
    stop = asyncio.Event()
    install_stop_handlers(stop)
    logger.info(
        f"[Worker] {kind} 启动（instance={instance_id()}，pid={os.getpid()}，"
        f"mode={settings.execution_mode}，bus={settings.event_bus}）"
    )
    heartbeat = asyncio.create_task(_heartbeat_loop(stop), name="worker-heartbeat")
    try:
        await body(stop)
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[Worker] {kind} 异常退出: {exc}")
        raise
    finally:
        # 收到 SIGTERM 后先停止心跳（探针不再判为就绪），再退出当前任务。
        stop.set()
        heartbeat.cancel()
        try:
            await heartbeat
        except (asyncio.CancelledError, Exception) as exc:
            log_swallowed(__name__, "run_worker_shutdown", exc, level="debug")
        logger.info(f"[Worker] {kind} 已停止")
