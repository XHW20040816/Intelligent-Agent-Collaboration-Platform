"""事件总线的连接重试：启动顺序不该决定 Worker 能不能干活。

``apply -k`` 会把中间件和 Worker 一起拉起，中间件通常更慢。原来的
``consume()`` 只调用一次底层循环，``consumer.start()`` 失败一次协程就结束，
而进程、日志、心跳、readiness 全都正常 —— 副本"就绪"却永不消费。
"""
from __future__ import annotations

import asyncio

import pytest

from app.config import settings
from app.core import consumer_health
from app.pro import bus


def test_event_signature_rejects_tampering(monkeypatch):
    monkeypatch.setattr(settings, "event_signing_key", "test-signing-key")
    envelope = bus.sign_envelope({"topic": "t", "payload": {"task_id": "a"}})
    assert bus.verify_envelope(envelope)
    envelope["payload"]["task_id"] = "b"
    assert not bus.verify_envelope(envelope)
    assert not bus.verify_envelope({"topic": "t", "payload": {}})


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
    """只提供 _assert_brokers_resolvable 需要的形状（broker 元数据）。

    aiokafka 0.11 的 ``cluster.brokers()`` 返回 ``set``，更早的版本返回
    ``dict``。假对象必须能模拟这两种形状——第一版只造了 dict，于是
    ``brokers().values()`` 在真集群上是 AttributeError，而单测全绿。
    """

    def __init__(self, hosts: list[str], shape: str = "dict", raises: bool = False) -> None:
        metas = [_Meta(h) for h in hosts]

        def brokers(_self):
            if raises:
                raise RuntimeError("元数据还没到齐")
            if shape == "set":
                return set(metas)
            return dict(enumerate(metas))

        self._client = type(
            "Client",
            (),
            {"cluster": type("Cluster", (), {"brokers": brokers})()},
        )()


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["dict", "set"])
async def test_unresolvable_broker_address_triggers_reconnect(shape):
    """broker 地址解析不了时必须抛错重连，而不是"入组了但一条都消费不到"。

    实测场景：单副本时 advertised.listeners 是 kafka-0.kafka，改成三副本的
    headless 域名后，已经运行中的客户端仍用缓存里的旧地址。aiokafka 只在日志
    里刷 "Unable connect to node with id 0"，getmany 一直返回空批，位点不提交，
    心跳仍报 consumers=2/2。这里把它变成可重连的显式失败。
    """
    consumer = _FakeConsumer(["kafka-0.kafka-headless.invalid", "localhost"], shape=shape)
    with pytest.raises(bus.EventBusUnavailable) as exc:
        await bus._assert_brokers_resolvable(consumer, "topic-x")
    assert "无法解析" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["dict", "set"])
async def test_resolvable_brokers_pass_preflight(shape):
    consumer = _FakeConsumer(["localhost", "127.0.0.1"], shape=shape)
    await bus._assert_brokers_resolvable(consumer, "topic-x")


@pytest.mark.asyncio
async def test_preflight_never_breaks_consumption():
    """预检本身是"体检"，不是"门禁"：拿不到元数据时必须放行。

    真集群上 ``cluster.brokers()`` 在 bootstrap 成功的一瞬间返回 ``set``，
    旧实现 ``.values()`` 抛 AttributeError——连上了却永远 mark 不上 alive，
    Worker 一直 0/1，日志里只有重连警告。校验代码不能成为故障源。
    """
    consumer = _FakeConsumer(["localhost"], raises=True)
    await bus._assert_brokers_resolvable(consumer, "topic-x")
