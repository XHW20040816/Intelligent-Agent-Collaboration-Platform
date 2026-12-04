"""Pro 事件总线：Kafka 优先，未配置/依赖缺失时回退 Redis Streams。

生产环境通过 ``KAFKA_BOOTSTRAP_SERVERS`` + ``aiokafka`` 走 Kafka；
本地演示与 CI 不引入 Kafka 时，Redis Streams 提供同等的"主题 + 消费组 +
手动确认 + 死信"语义，保证同一套业务代码可运行（不宣称生产高可用）。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

from loguru import logger

from app.config import settings
from app.core.redis_client import get_redis


class EventBusUnavailable(RuntimeError):
    """总线不可用：调用方应保留 Outbox 记录并稍后重试。"""


def bus_mode() -> str:
    """返回实际使用的总线类型：kafka / redis。"""
    configured = (settings.event_bus or "auto").lower()
    if configured == "kafka":
        return "kafka"
    if configured == "redis":
        return "redis"
    # auto：配置了地址且依赖可导入才选 Kafka
    if settings.kafka_bootstrap_servers and _kafka_importable():
        return "kafka"
    return "redis"


_producer = None
_producer_lock = asyncio.Lock()


def _kafka_security_kwargs() -> dict:
    """按配置生成 aiokafka 的认证参数，兼容自建与托管 Kafka。

    自建（compose）走 PLAINTEXT；阿里云/Confluent/MSK 等托管实例通常要求
    SASL_PLAINTEXT 或 SASL_SSL，凭据从环境变量注入，避免写死在代码里。
    """
    protocol = (settings.kafka_security_protocol or "PLAINTEXT").upper()
    if protocol == "PLAINTEXT":
        return {}
    kwargs: dict = {"security_protocol": protocol}
    if protocol.startswith("SASL"):
        kwargs["sasl_mechanism"] = (settings.kafka_sasl_mechanism or "PLAIN").upper()
        kwargs["sasl_plain_username"] = settings.kafka_sasl_username
        kwargs["sasl_plain_password"] = settings.kafka_sasl_password
    return kwargs


def _kafka_importable() -> bool:
    try:
        import aiokafka  # noqa: F401
    except Exception:
        return False
    return True


async def _get_kafka_producer():
    global _producer
    if _producer is not None:
        return _producer
    async with _producer_lock:
        if _producer is None:
            from aiokafka import AIOKafkaProducer

            producer = AIOKafkaProducer(
                bootstrap_servers=settings.kafka_bootstrap_servers,
                acks="all",
                enable_idempotence=True,
                **_kafka_security_kwargs(),
            )
            await producer.start()
            _producer = producer
    return _producer


async def close_bus() -> None:
    global _producer
    if _producer is not None:
        try:
            await _producer.stop()
        except Exception:
            pass
        _producer = None


def make_envelope(
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    partition_key: str,
    payload: dict,
    event_version: int = 1,
    event_id: str | None = None,
) -> dict:
    """统一事件信封（对应实施方案 7.3）。"""
    from datetime import datetime, timezone

    return {
        "event_id": event_id or f"evt_{uuid.uuid4().hex}",
        "event_type": event_type,
        "event_version": event_version,
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "partition_key": partition_key,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }


async def publish(topic: str, key: str, envelope: dict) -> None:
    """发布一条事件；失败抛 EventBusUnavailable，让 Relay 保留 Outbox 重试。"""
    mode = bus_mode()
    try:
        if mode == "kafka":
            producer = await _get_kafka_producer()
            await producer.send_and_wait(
                topic,
                json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
                key=(key or "").encode("utf-8"),
            )
        else:
            r = await get_redis()
            await r.xadd(
                f"iacp:bus:{topic}",
                {"payload": json.dumps(envelope, ensure_ascii=False)},
                maxlen=10000,
                approximate=True,
            )
    except EventBusUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转换为总线不可用
        raise EventBusUnavailable(f"{mode} publish failed: {exc}") from exc


async def _process_stream_message(r, stream: str, group: str, msg_id, fields, handler, topic: str) -> None:
    """处理单条 Stream 消息。

    只有「处理完成」或「明确失败并进 DLQ」才 ACK。协程被取消（进程关闭）时
    不 ACK，消息留在 PEL，重启后由 XAUTOCLAIM 交给其他消费者，避免执行命令
    在发布成功后被静默丢弃。
    """
    raw = fields.get("payload", "{}")
    try:
        envelope = json.loads(raw) if isinstance(raw, str) else json.loads(raw.decode())
        await handler(envelope)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[Bus] 事件处理失败（{topic}/{msg_id}）: {exc}")
        try:
            await r.xadd(
                f"iacp:bus:{topic}.dlq",
                {"payload": raw, "error": str(exc)[:500]},
                maxlen=2000,
                approximate=True,
            )
        except Exception:
            pass
        # 毒消息/业务失败：进 DLQ 后 ACK，避免无限重投堵塞分区
        try:
            await r.xack(stream, group, msg_id)
        except Exception:
            pass
    else:
        try:
            await r.xack(stream, group, msg_id)
        except Exception:
            pass


async def _redis_consume(topic: str, group: str, consumer: str, handler, stop: asyncio.Event):
    r = await get_redis()
    stream = f"iacp:bus:{topic}"
    try:
        await r.xgroup_create(stream, group, id="0", mkstream=True)
    except Exception:
        # BUSYGROUP：消费组已存在
        pass

    claim_cursor = "0-0"
    claim_failures = 0
    while not stop.is_set():
        # 先接管崩溃消费者遗留的 pending 消息（空闲超过阈值才接管）
        if claim_failures < 3:
            try:
                claimed = await r.xautoclaim(
                    stream,
                    group,
                    consumer,
                    min_idle_time=settings.pro_stream_claim_idle_ms,
                    start_id=claim_cursor,
                    count=10,
                )
                claim_failures = 0
                next_cursor = claimed[0] if len(claimed) > 0 else "0-0"
                claim_cursor = next_cursor if next_cursor not in (None, "0-0") else "0-0"
                for msg_id, fields in (claimed[1] if len(claimed) > 1 else []) or []:
                    if fields is None:
                        continue
                    await _process_stream_message(r, stream, group, msg_id, fields, handler, topic)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis <6.2 不支持 XAUTOCLAIM
                claim_failures += 1
                if claim_failures == 1:
                    logger.warning(f"[Bus] Redis Stream 接管失败（{topic}）: {exc}")

        try:
            entries = await r.xreadgroup(
                groupname=group,
                consumername=consumer,
                streams={stream: ">"},
                count=10,
                block=int(settings.pro_worker_poll_seconds * 1000),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Bus] Redis Stream 读取失败（{topic}）: {exc}")
            await asyncio.sleep(settings.pro_worker_poll_seconds)
            continue

        for _stream, messages in entries or []:
            for msg_id, fields in messages:
                await _process_stream_message(r, stream, group, msg_id, fields, handler, topic)


async def _kafka_consume(topic: str, group: str, consumer_id: str, handler, stop: asyncio.Event):
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=group,
        client_id=consumer_id,
        auto_offset_reset=settings.kafka_auto_offset_reset,
        enable_auto_commit=False,
        **_kafka_security_kwargs(),
    )
    await consumer.start()
    try:
        while not stop.is_set():
            batch = await consumer.getmany(timeout_ms=int(settings.pro_worker_poll_seconds * 1000))
            for tp, messages in batch.items():
                for message in messages:
                    try:
                        envelope = json.loads(message.value.decode("utf-8"))
                        await handler(envelope)
                        await consumer.commit({tp: message.offset + 1})
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.error(f"[Bus] Kafka 事件处理失败（{topic}）: {exc}")
                        # 毒消息不阻塞分区：记录并提交，人工从日志/告警处理
                        await consumer.commit({tp: message.offset + 1})
    finally:
        await consumer.stop()


async def consume(topic: str, group: str, consumer_id: str, handler, stop: asyncio.Event) -> None:
    """消费指定主题直到 stop 置位。handler 接收事件信封 dict（可 async）。"""
    if bus_mode() == "kafka":
        await _kafka_consume(topic, group, consumer_id, handler, stop)
    else:
        await _redis_consume(topic, group, consumer_id, handler, stop)


def default_consumer_id(kind: str) -> str:
    return settings.worker_id or f"{kind}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
