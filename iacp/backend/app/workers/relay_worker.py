"""Outbox Relay Worker：把待发布事件发到 Kafka/Redis Streams。"""
from __future__ import annotations

import asyncio

from app.pro.bus import close_bus
from app.pro.outbox import relay_loop
from app.workers.common import run_worker


async def _main(stop: asyncio.Event) -> None:
    try:
        await relay_loop(stop)
    finally:
        await close_bus()


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    asyncio.run(run_worker("outbox-relay", _main))
