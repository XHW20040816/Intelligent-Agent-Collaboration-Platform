"""进程内消费者状态：供 Worker 心跳与就绪探针判断「订阅是否真的在消费」。

Pod ``Running`` 不等于在干活。Kafka / Redis 比 Worker 晚就绪时，
``consumer.start()`` 会失败一次；如果消费协程就此退出，进程仍在、
心跳协程照常刷文件、readiness 通过，但一条消息都不会被消费 ——
外观健康、实际停摆，只有真灌消息才看得出来。

这里记录每个订阅的入组状态，心跳文件第二行输出 ``consumers=alive/total``，
``scripts/worker_healthcheck.py`` 据此把「全部订阅都没连上」判为不就绪。

刻意做成无依赖模块：``app.pro.bus``（生产侧）与 ``app.workers.common``
（生命周期）都要用，任一方作为另一方的依赖都会引入不必要的耦合。
"""
from __future__ import annotations

_registry: dict[str, bool] = {}


def mark(name: str, alive: bool) -> None:
    """标记某个订阅的可用状态。name 用主题名即可，便于日志对照。"""
    _registry[name] = alive


def reset(*names: str) -> None:
    """移除订阅记录（正常停止时用），避免残留影响下一次快照。"""
    for name in names:
        _registry.pop(name, None)


def snapshot() -> tuple[int, int]:
    """返回（已连接的订阅数，订阅总数）。"""
    total = len(_registry)
    alive = sum(1 for value in _registry.values() if value)
    return alive, total


def describe() -> str:
    items = ", ".join(f"{name}={'up' if ok else 'down'}" for name, ok in sorted(_registry.items()))
    return items or "无订阅"
