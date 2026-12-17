"""Pro 事件总线：Kafka 优先，未配置/依赖缺失时回退 Redis Streams。

生产环境通过 ``KAFKA_BOOTSTRAP_SERVERS`` + ``aiokafka`` 走 Kafka；
本地演示与 CI 不引入 Kafka 时，Redis Streams 提供同等的"主题 + 消费组 +
手动确认 + 死信"语义，保证同一套业务代码可运行（不宣称生产高可用）。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import socket
import uuid

from loguru import logger

from app.config import is_production, settings
from app.core import consumer_health
from app.core.observability import log_swallowed
from app.core.redis_client import get_redis


class EventBusUnavailable(RuntimeError):
    """总线不可用：调用方应保留 Outbox 记录并稍后重试。"""


def _signing_key() -> str:
    """事件签名密钥：优先专用 EVENT_SIGNING_KEY；生产回退 AGENT_TASK_TOKEN。

    本地/测试（ENVIRONMENT=development）默认关闭签名，避免开发环境每次
    手工 xadd 都要签名；生产环境 AGENT_TASK_TOKEN 是必填 Secret，因此不会
    出现“空密钥静默跳过校验”。要本地也强制签名，显式设 EVENT_SIGNING_KEY。
    """
    if settings.event_signing_key:
        return settings.event_signing_key.strip()
    # 用 is_production() 而不是字符串等值比较：ENVIRONMENT=prod 也必须
    # 走签名，否则改个环境名就能静默关掉校验。
    if is_production():
        return (settings.agent_task_token or "").strip()
    return ""


def _canonical_envelope(envelope: dict) -> str:
    body = {k: v for k, v in envelope.items() if k != "signature"}
    return json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def sign_envelope(envelope: dict) -> dict:
    """给事件信封加 HMAC-SHA256 签名，防止拿到总线写权限的人伪造命令。"""
    key = _signing_key()
    if not key:
        return envelope
    signed = dict(envelope)
    signed.pop("signature", None)
    signed["signature"] = hmac.new(
        key.encode("utf-8"),
        _canonical_envelope(signed).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return signed


def verify_envelope(envelope: dict) -> bool:
    key = _signing_key()
    if not key:
        return True
    provided = str(envelope.get("signature") or "")
    if not provided:
        return False
    expected = hmac.new(
        key.encode("utf-8"),
        _canonical_envelope(envelope).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(provided, expected)


def _require_kafka(trigger: str) -> None:
    """选了 Kafka 就必须有 aiokafka；不再"装不上就退回 Redis Streams"。"""
    if not _kafka_importable():
        raise RuntimeError(
            f"{trigger}，但 aiokafka 不可用：总线没有'缺依赖就换一种队列语义'的路径。"
            "装 aiokafka，或显式设置 EVENT_BUS=redis（Streams 总线）。"
        )


def bus_mode() -> str:
    """返回实际使用的总线类型：kafka / redis。

    ``auto`` 只为兼容旧配置保留：给了 ``KAFKA_BOOTSTRAP_SERVERS`` 就等于选了
    Kafka，此时缺 aiokafka 直接报错；没给地址才是 Redis Streams。写错的值
    也报错，不再默默当 redis。
    """
    configured = (settings.event_bus or "auto").strip().lower()
    if configured == "kafka":
        _require_kafka("EVENT_BUS=kafka")
        return "kafka"
    if configured == "redis":
        return "redis"
    if configured == "auto":
        # 兼容旧配置：给了地址就等于选了 Kafka（缺依赖报错，不静默改道）
        if settings.kafka_bootstrap_servers:
            _require_kafka("已配置 KAFKA_BOOTSTRAP_SERVERS（EVENT_BUS=auto）")
            return "kafka"
        return "redis"
    raise RuntimeError(
        f"EVENT_BUS={configured!r} 无法识别：只接受 kafka / redis / auto"
        "（写错的值不再被当成 redis）"
    )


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
        except Exception as exc:
            log_swallowed(__name__, "close_bus", exc, level="warning")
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
    envelope = sign_envelope(envelope)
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
                maxlen=settings.event_stream_maxlen,
                approximate=False,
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
        if not verify_envelope(envelope):
            logger.error(f"[Bus] 拒绝未签名/签名错误的事件（{topic}/{msg_id}）")
            await r.xadd(
                f"iacp:bus:{topic}.dlq",
                {"payload": raw, "error": "invalid signature"},
                maxlen=2000,
                approximate=True,
            )
            await r.xack(stream, group, msg_id)
            return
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
        except Exception as exc:
            log_swallowed(__name__, "_process_stream_message", exc, level="warning")
        # 毒消息/业务失败：进 DLQ 后 ACK，避免无限重投堵塞分区
        try:
            await r.xack(stream, group, msg_id)
        except Exception as exc:
            log_swallowed(__name__, "_process_stream_message", exc, level="warning")
    else:
        try:
            await r.xack(stream, group, msg_id)
        except Exception as exc:
            log_swallowed(__name__, "_process_stream_message", exc, level="warning")


async def _claim_pending_legacy(
    r, stream: str, group: str, consumer: str, min_idle_ms: int, count: int = 10
) -> list[tuple[str, dict]]:
    """Redis < 6.2 的等价接管：XPENDING 列未确认消息，XCLAIM 转移超时的。

    ``XAUTOCLAIM`` 与 ``XPENDING ... IDLE`` 都是 6.2 才有的命令；Windows 演示包
    自带的是 5.0，直接调用只会得到 ``unknown command``。这里用 5.0 就有的
    ``XPENDING``（不带 IDLE 过滤，取回全部未确认项后在本地按空闲时长筛）+
    ``XCLAIM MIN-IDLE-TIME``（5.0 起支持）实现同样语义：只接管崩溃消费者
    遗留、且空闲超过阈值的消息。
    """
    pending = await r.xpending_range(stream, group, min="-", max="+", count=count * 5)
    idle_ids = [
        item["message_id"]
        for item in pending or []
        if int(item.get("time_since_delivered") or 0) >= min_idle_ms
    ][:count]
    if not idle_ids:
        return []
    claimed = await r.xclaim(
        stream, group, consumer, min_idle_time=min_idle_ms, message_ids=idle_ids
    )
    return [(msg_id, fields) for msg_id, fields in claimed or [] if fields is not None]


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
    legacy_claim = False
    legacy_warned = False
    consumer_health.mark(topic, True)
    logger.info(f"[Bus] Redis Stream 已订阅（stream={stream}，group={group}，consumer={consumer}）")
    while not stop.is_set():
        min_idle = settings.pro_stream_claim_idle_ms
        # 先接管崩溃消费者遗留的 pending 消息（空闲超过阈值才接管）
        if legacy_claim:
            try:
                for msg_id, fields in await _claim_pending_legacy(
                    r, stream, group, consumer, min_idle
                ):
                    await _process_stream_message(
                        r, stream, group, msg_id, fields, handler, topic
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 每条轮询都可能失败，只报一次，避免刷屏掩盖真正的故障
                if not legacy_warned:
                    legacy_warned = True
                    logger.warning(f"[Bus] Redis Stream 接管失败（{topic}）: {exc}")
        elif claim_failures < 3:
            try:
                claimed = await r.xautoclaim(
                    stream,
                    group,
                    consumer,
                    min_idle_time=min_idle,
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
                if claim_failures >= 3:
                    # 连续失败基本可判定是命令不支持：切到 5.0 兼容路径。
                    # 不切换的话，崩溃消费者遗留的消息永远不会被接管，
                    # 只能等人工处理，等于丢消息。
                    legacy_claim = True
                    logger.warning(
                        f"[Bus] XAUTOCLAIM 不可用（需要 Redis ≥ 6.2），"
                        f"改用 XPENDING+XCLAIM 接管（{topic}）"
                    )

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


async def _assert_brokers_resolvable(consumer, topic: str) -> None:
    """入组后校验元数据里的 broker 主机名能不能解析。

    broker 的 advertised 地址一变（单副本时的 ``kafka-0.kafka`` 换成三副本的
    headless 域名），长期运行的客户端会一直用缓存里的旧地址：aiokafka 只在
    日志里刷 ``Unable connect to node with id 0: Name or service not known``，
    ``getmany`` 照常返回空批、位点永不提交。心跳照写、readiness 通过、消费组
    却一条消息都不动——和"启动时连不上"是同一类假活，只是发生在运行期。

    这里解析失败就抛出，交给外层指数退避重连：重建 consumer 会从
    bootstrap 重新拉元数据，地址随之刷新，不必人工重启 Pod。

    刻意不假设 ``cluster.brokers()`` 的返回类型：aiokafka 0.11 返回的是
    ``set``，更早的版本是 ``dict``。第一版写成 ``brokers().values()``，在
    bootstrap 成功、元数据到齐的那一刻抛 ``'set' object has no attribute
    'values'``——连接明明是通的，却被自己的探针判成"总线不可用"，
    消费者永远等不到 mark(alive)：Pod 一直 0/1，日志里只有重连警告。
    这是"校验代码本身成了故障源"，所以下面按形状兼容，并且任何异常
    都不许阻断消费。
    """
    cluster = getattr(getattr(consumer, "_client", None), "cluster", None)
    brokers = getattr(cluster, "brokers", None)
    if not callable(brokers):
        return
    try:
        raw = brokers()
    except Exception:  # noqa: BLE001 - 元数据还没到齐时拿不到，交给下一轮重连
        return
    if isinstance(raw, dict):
        metas = list(raw.values())
    elif isinstance(raw, (set, list, tuple)):
        metas = list(raw)
    else:
        return

    loop = asyncio.get_running_loop()
    bad: list[str] = []
    for meta in metas:
        host = getattr(meta, "host", None)
        if not host:
            continue
        try:
            await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            bad.append(f"{host}: {exc}")
    if bad:
        raise EventBusUnavailable(
            f"Kafka 元数据不可用（{topic}），broker 地址无法解析: {'; '.join(bad[:3])}"
        )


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
        await _assert_brokers_resolvable(consumer, topic)
        consumer_health.mark(topic, True)
        logger.info(
            f"[Bus] Kafka 已入组（topic={topic}，group={group}，consumer={consumer_id}）"
        )
        attempts: dict[str, int] = {}
        while not stop.is_set():
            batch = await consumer.getmany(timeout_ms=int(settings.pro_worker_poll_seconds * 1000))
            for tp, messages in batch.items():
                for message in messages:
                    key = f"{tp.topic}:{tp.partition}:{message.offset}"
                    try:
                        envelope = json.loads(message.value.decode("utf-8"))
                        if not verify_envelope(envelope):
                            logger.error(
                                f"[Bus] 拒绝未签名/签名错误的事件（{topic}/{key}）"
                            )
                            await consumer.commit({tp: message.offset + 1})
                            attempts.pop(key, None)
                            continue
                        await handler(envelope)
                        await consumer.commit({tp: message.offset + 1})
                        attempts.pop(key, None)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        # 瞬态 DB/网络异常不能直接 commit：重投几次再放弃，
                        # 否则一条临时故障会把执行命令永久丢掉。
                        attempts[key] = attempts.get(key, 0) + 1
                        if attempts[key] <= 5:
                            logger.warning(
                                f"[Bus] Kafka 事件处理失败（{topic}/{key}，"
                                f"第 {attempts[key]} 次），退回 offset 重试: {exc}"
                            )
                            await consumer.seek(tp, message.offset)
                            break
                        logger.error(
                            f"[Bus] Kafka 事件重试 5 次仍失败，放弃并提交（{topic}/{key}）: {exc}"
                        )
                        await consumer.commit({tp: message.offset + 1})
                        attempts.pop(key, None)
    finally:
        await consumer.stop()


CONNECT_BACKOFF_INITIAL_SECONDS = 1.0
CONNECT_BACKOFF_MAX_SECONDS = 30.0


async def consume(topic: str, group: str, consumer_id: str, handler, stop: asyncio.Event) -> None:
    """消费指定主题直到 stop 置位。handler 接收事件信封 dict（可 async）。

    连接失败按指数退避重试，不静默退出：Worker 与 Kafka / Redis 的启动顺序
    不保证（`apply -k` 时中间件与 Worker 同时拉起，中间件通常更慢）。若
    ``consumer.start()`` 失败一次就结束消费协程，进程仍在、心跳
    照写、readiness 通过 —— 副本"看起来就绪"，实际一条消息都不消费，
    只有真灌消息才能发现，故此处按指数退避重试、不静默退出。
    """
    backoff = CONNECT_BACKOFF_INITIAL_SECONDS
    mode = bus_mode()
    while not stop.is_set():
        try:
            if mode == "kafka":
                await _kafka_consume(topic, group, consumer_id, handler, stop)
            else:
                await _redis_consume(topic, group, consumer_id, handler, stop)
            if stop.is_set():
                return
            # 没收到停止信号却返回了：底层循环提前结束，按断连处理
            raise EventBusUnavailable(f"{mode} 消费循环意外退出（{topic}）")
        except asyncio.CancelledError:
            consumer_health.mark(topic, False)
            raise
        except Exception as exc:  # noqa: BLE001 - 任何连接类异常都要退避重连
            consumer_health.mark(topic, False)
            logger.warning(
                f"[Bus] 消费者不可用（{mode}，{topic}），{backoff:.0f}s 后重连: {exc}"
            )
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, CONNECT_BACKOFF_MAX_SECONDS)
        else:
            backoff = CONNECT_BACKOFF_INITIAL_SECONDS


def default_consumer_id(kind: str) -> str:
    return settings.worker_id or f"{kind}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
