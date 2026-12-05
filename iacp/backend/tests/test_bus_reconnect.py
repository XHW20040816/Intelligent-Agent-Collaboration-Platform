"""事件总线的连接重试：启动顺序不该决定 Worker 能不能干活。

``apply -k`` 会把中间件和 Worker 一起拉起，中间件通常更慢。原来的
``consume()`` 只调用一次底层循环，``consumer.start()`` 失败一次协程就结束，
而进程、日志、心跳、readiness 全都正常 —— 副本"就绪"却永不消费。
"""
from __future__ import annotations

import asyncio

import pytest

from app.core import consumer_health
from app.pro import bus


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch):
    # 退避基数压到毫秒级，测试不依赖真实等待
    monkeypatch.setattr(bus, "CONNECT_BACKOFF_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(bus, "CONNECT_BACKOFF_MAX_SECONDS", 0.02)
    consumer_health.reset("topic-x")
    yield
    consumer_health.reset("topic-x")


@pytest.mark.asyncio
async def test_consume_retries_until_connected(monkeypatch):
    attempts = 0
    connected = asyncio.Event()

    async def flaky(topic, group, consumer_id, handler, stop):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ConnectionError("kafka 尚未就绪")
        consumer_health.mark(topic, True)
        connected.set()
        await stop.wait()

    monkeypatch.setattr(bus, "_kafka_consume", flaky)
    monkeypatch.setattr(bus, "bus_mode", lambda: "kafka")

    stop = asyncio.Event()
    task = asyncio.create_task(bus.consume("topic-x", "g", "c", None, stop))
    await asyncio.wait_for(connected.wait(), timeout=5)

    assert attempts == 3, "连接失败必须重试而不是放弃"
    assert consumer_health.snapshot() == (1, 1)

    stop.set()
    await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_consume_marks_subscription_down_on_failure(monkeypatch):
    async def always_fails(*_args, **_kwargs):
        raise ConnectionError("redis 不可达")

    monkeypatch.setattr(bus, "_redis_consume", always_fails)
    monkeypatch.setattr(bus, "bus_mode", lambda: "redis")

    stop = asyncio.Event()
    task = asyncio.create_task(bus.consume("topic-x", "g", "c", None, stop))
    await asyncio.sleep(0.05)
    # 全部订阅断开 → 探针判不就绪，运维能看到"没在消费"
    assert consumer_health.snapshot() == (0, 1)

    stop.set()
    await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_consume_reconnects_when_loop_exits_without_stop(monkeypatch):
    """底层循环提前返回（如心跳线程被吞掉异常）也要重连，不能静默退出。"""
    calls = 0

    async def returns_immediately(*_args, **_kwargs):
        nonlocal calls
        calls += 1

    monkeypatch.setattr(bus, "_kafka_consume", returns_immediately)
    monkeypatch.setattr(bus, "bus_mode", lambda: "kafka")

    stop = asyncio.Event()
    task = asyncio.create_task(bus.consume("topic-x", "g", "c", None, stop))
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert calls >= 2


class _Meta:
    def __init__(self, host: str) -> None:
        self.host = host


class _FakeConsumer:
    """只提供 _assert_brokers_resolvable 需要的形状（broker 元数据）。"""

    def __init__(self, hosts: list[str]) -> None:
        self._client = type(
            "Client",
            (),
            {"cluster": type("Cluster", (), {"brokers": lambda _self: {
                0: _Meta(hosts[0]),
                **{i + 1: _Meta(h) for i, h in enumerate(hosts[1:])},
            }})()},
        )()


@pytest.mark.asyncio
async def test_unresolvable_broker_address_triggers_reconnect():
    """broker 地址解析不了时必须抛错重连，而不是"入组了但一条都消费不到"。

    实测场景：单副本时 advertised.listeners 是 kafka-0.kafka，改成三副本的
    headless 域名后，已经运行中的客户端仍用缓存里的旧地址。aiokafka 只在日志
    里刷 "Unable connect to node with id 0"，getmany 一直返回空批，位点不提交，
    心跳仍报 consumers=2/2。这里把它变成可重连的显式失败。
    """
    consumer = _FakeConsumer(["kafka-0.kafka-headless.invalid", "localhost"])
    with pytest.raises(bus.EventBusUnavailable) as exc:
        await bus._assert_brokers_resolvable(consumer, "topic-x")
    assert "无法解析" in str(exc.value)


@pytest.mark.asyncio
async def test_resolvable_brokers_pass_preflight():
    consumer = _FakeConsumer(["localhost", "127.0.0.1"])
    await bus._assert_brokers_resolvable(consumer, "topic-x")
