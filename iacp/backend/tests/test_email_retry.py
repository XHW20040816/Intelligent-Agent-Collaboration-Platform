"""邮件投递保障：指数退避重试、退信分类、限流与投递留痕。"""
from __future__ import annotations

import smtplib
import uuid

import pytest
import pytest_asyncio

from app.config import settings
from app.services import email_notifier


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    """ASGI/DB 连接池可能绑在旧事件循环上，测试间重置避免 greenlet 报错。"""
    from app.api.deps import engine
    from app.core import redis_client

    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    # 测试前也 dispose：丢弃上个测试遗留的旧事件循环连接，否则 _log_delivery
    # 复用旧循环连接会抛 greenlet 错被静默吞掉，投递留痕写入随机失败。
    await engine.dispose()
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


@pytest.fixture(autouse=True)
def _enable_channel(monkeypatch):
    monkeypatch.setattr(settings, "notify_email_enabled", True)
    monkeypatch.setattr(settings, "smtp_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.test.local")
    monkeypatch.setattr(settings, "smtp_from", "iacp@test.local")
    monkeypatch.setattr(settings, "email_retry_attempts", 3)
    monkeypatch.setattr(settings, "email_retry_backoff_seconds", 0.01)
    monkeypatch.setattr(settings, "email_rate_limit_per_hour", 10)


@pytest.fixture(autouse=True)
def _clean_rate_limit():
    """清理真实 Redis 中的限流计数，避免全量重跑累计触发限流。"""
    try:
        import redis

        from app.config import settings as s

        client = redis.Redis.from_url(s.redis_url, decode_responses=True, protocol=2)
        keys = list(client.scan_iter("email:ratelimit:*"))
        if keys:
            client.delete(*keys)
        client.close()
    except Exception:
        pass
    yield


@pytest.mark.asyncio
async def test_send_email_retries_then_sends(monkeypatch):
    """临时性失败（超时/连接错误）按退避重试，第二次成功并留痕 sent。"""
    calls = {"n": 0}

    def flaky_send(to, subject, body):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("connect timed out")

    monkeypatch.setattr(email_notifier, "_send_sync", flaky_send)
    ok = await email_notifier.send_email("dev@example.com", "subject", "body")
    assert ok is True
    assert calls["n"] == 2

    row = await _last_delivery("dev@example.com")
    assert row is not None and row.status == "sent" and row.attempts == 2


@pytest.mark.asyncio
async def test_send_email_bounced_no_retry(monkeypatch):
    """收件人被拒 = 退信，不应重试，直接留痕 bounced。"""
    calls = {"n": 0}

    def refusing(to, subject, body):
        calls["n"] += 1
        raise smtplib.SMTPRecipientsRefused({"bad@example.com": (550, b"no such user")})

    monkeypatch.setattr(email_notifier, "_send_sync", refusing)
    ok = await email_notifier.send_email("bad@example.com", "subject", "body")
    assert ok is False
    assert calls["n"] == 1  # 退信不重试

    row = await _last_delivery("bad@example.com")
    assert row is not None and row.status == "bounced"


@pytest.mark.asyncio
async def test_send_email_failed_after_max_attempts(monkeypatch):
    """持续失败重试到上限，留痕 failed 并返回 False。"""
    calls = {"n": 0}

    def always_fail(to, subject, body):
        calls["n"] += 1
        raise ConnectionError("network unreachable")

    monkeypatch.setattr(email_notifier, "_send_sync", always_fail)
    ok = await email_notifier.send_email("dead@example.com", "subject", "body")
    assert ok is False
    assert calls["n"] == settings.email_retry_attempts

    row = await _last_delivery("dead@example.com")
    assert row is not None and row.status == "failed"
    assert row.attempts == settings.email_retry_attempts


@pytest.mark.asyncio
async def test_send_email_rate_limited(monkeypatch):
    """超过每收件人每小时配额：跳过发送并留痕 skipped。"""
    monkeypatch.setattr(settings, "email_rate_limit_per_hour", 1)
    monkeypatch.setattr(email_notifier, "_send_sync", lambda *a: None)

    first = await email_notifier.send_email("busy@example.com", "s1", "b")
    assert first is True
    second = await email_notifier.send_email("busy@example.com", "s2", "b")
    assert second is False

    row = await _last_delivery("busy@example.com")
    assert row is not None and row.status == "skipped" and "rate" in row.last_error.lower()


@pytest.mark.asyncio
async def test_delivery_log_records_task_id(monkeypatch):
    """related_task_id 贯通到投递日志，退信可溯源到任务。"""
    monkeypatch.setattr(email_notifier, "_send_sync", lambda *a: None)
    task_id = f"task-{uuid.uuid4().hex[:8]}"
    await email_notifier.send_email("trace@example.com", "s", "b", related_task_id=task_id)
    row = await _last_delivery("trace@example.com")
    assert row is not None and row.related_task_id == task_id


async def _last_delivery(recipient: str):
    from sqlalchemy import select

    from app.api.deps import async_session
    from app.api.deps import engine as _engine
    from app.models.email_delivery import EmailDeliveryLog

    try:
        async with async_session() as db:
            row = (
                await db.execute(
                    select(EmailDeliveryLog)
                    .where(EmailDeliveryLog.recipient == recipient)
                    .order_by(EmailDeliveryLog.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
            if row:
                await db.refresh(row)
            return row
    finally:
        await _engine.dispose()
