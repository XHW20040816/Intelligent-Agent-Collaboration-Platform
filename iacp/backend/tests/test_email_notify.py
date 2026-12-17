"""任务终态邮件通知：配置门控、报文生成、SMTP 发送与旁路容错。"""
from __future__ import annotations

import asyncio
import smtplib
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services import email_notifier as en


@pytest.fixture
def smtp_on(monkeypatch):
    """把 SMTP 配置成"已启用"，避免依赖真实环境变量。"""
    monkeypatch.setattr(settings, "notify_email_enabled", True)
    monkeypatch.setattr(settings, "smtp_enabled", True)
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 465)
    monkeypatch.setattr(settings, "smtp_username", "robot@example.com")
    monkeypatch.setattr(settings, "smtp_password", "secret")
    monkeypatch.setattr(settings, "smtp_from", "robot@example.com")
    monkeypatch.setattr(settings, "smtp_use_ssl", True)
    monkeypatch.setattr(settings, "smtp_start_tls", False)
    monkeypatch.setattr(settings, "frontend_base_url", "https://iacp.example.com")
    yield


@pytest.fixture
def smtp_off(monkeypatch):
    monkeypatch.setattr(settings, "smtp_enabled", False)
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "smtp_from", "")


def test_build_task_email_contains_status_and_link():
    subject, body = en.build_task_email(
        "做一个资产管理系统", "completed", "task-12345678", "https://iacp.example.com"
    )
    assert "已完成" in subject
    assert "做一个资产管理系统" in subject
    assert "task-12345678" in body
    assert "https://iacp.example.com/executions" in body
    assert "无需回复" in body


def test_build_task_email_handles_failed_and_unknown_status():
    subject, _ = en.build_task_email("", "failed", "abcdefgh")
    assert "失败" in subject
    assert "abcdefgh" in subject


def test_is_valid_email():
    assert en.is_valid_email("a@b.com")
    assert en.is_valid_email(" user.name+tag@sub.example.cn ")
    assert not en.is_valid_email("")
    assert not en.is_valid_email("a@b")
    assert not en.is_valid_email("a b@c.com")
    assert not en.is_valid_email(None)


def test_send_email_skips_when_disabled(smtp_off):
    assert asyncio.run(en.send_email("user@example.com", "s", "b")) is False


def test_send_email_skips_invalid_recipient(smtp_on):
    assert asyncio.run(en.send_email("not-an-email", "s", "b")) is False


def test_send_email_uses_ssl_and_login(smtp_on, monkeypatch):
    calls: dict = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            calls["init"] = (host, port, timeout)

        def login(self, user, pwd):
            calls["login"] = (user, pwd)

        def send_message(self, msg):
            calls["msg"] = msg

        def quit(self):
            calls["quit"] = True

    monkeypatch.setattr(en.smtplib, "SMTP_SSL", FakeSMTP)

    ok = asyncio.run(en.send_email("user@example.com", "主题", "正文"))
    assert ok is True
    assert calls["init"][0] == "smtp.example.com"
    assert calls["login"] == ("robot@example.com", "secret")
    assert calls["msg"]["To"] == "user@example.com"
    assert calls["msg"].get_content().strip() == "正文"
    assert calls["quit"] is True


def test_send_email_swallows_smtp_failure(smtp_on, monkeypatch):
    class BoomSMTP:
        def __init__(self, *a, **kw):
            raise smtplib.SMTPConnectError(421, "try later")

    monkeypatch.setattr(en.smtplib, "SMTP_SSL", BoomSMTP)
    assert asyncio.run(en.send_email("user@example.com", "s", "b")) is False


def test_send_email_uses_starttls_when_ssl_disabled(smtp_on, monkeypatch):
    monkeypatch.setattr(settings, "smtp_use_ssl", False)
    monkeypatch.setattr(settings, "smtp_start_tls", True)
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            calls.append("init")

        def starttls(self):
            calls.append("starttls")

        def login(self, *a):
            calls.append("login")

        def send_message(self, msg):
            calls.append("send")

        def quit(self):
            calls.append("quit")

    class FakeSSL:
        def __init__(self, *a, **kw):  # pragma: no cover - 不应被调用
            raise AssertionError("SSL 分支不应触发")

    monkeypatch.setattr(en.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(en.smtplib, "SMTP_SSL", FakeSSL)

    assert asyncio.run(en.send_email("user@example.com", "s", "b")) is True
    assert calls == ["init", "starttls", "login", "send", "quit"]


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    def __init__(self, email):
        self._email = email

    async def execute(self, _stmt):
        return _FakeResult(self._email)


@pytest.mark.asyncio
async def test_notify_task_terminal_schedules_mail_for_owner(smtp_on, monkeypatch):
    sent: list[tuple] = []

    async def fake_send(to, subject, body, related_task_id: str = ""):
        sent.append((to, subject, body, related_task_id))
        return True

    monkeypatch.setattr(en, "send_email", fake_send)
    task = SimpleNamespace(id="task-1", title="构建订单服务", owner_id="u1")

    assert await en.notify_task_terminal(_FakeDB("owner@example.com"), task, "completed") is True
    await asyncio.sleep(0.05)
    assert sent and sent[0][0] == "owner@example.com"
    assert "已完成" in sent[0][1]


@pytest.mark.asyncio
async def test_notify_task_terminal_holds_strong_reference_to_background_task(
    smtp_on, monkeypatch
):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_send(to, subject, body, related_task_id: str = ""):
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(en, "send_email", slow_send)
    task = SimpleNamespace(id="task-keep", title="x", owner_id="u1")
    before = set(en._background_tasks)

    assert await en.notify_task_terminal(_FakeDB("owner@example.com"), task, "completed") is True
    await started.wait()

    # 事件循环对 task 只持弱引用：模块不留引用时，后台发送可能在跑完前被 GC，
    # 表现为"任务完成邮件偶尔不发"。
    assert len(en._background_tasks) == len(before) + 1

    release.set()
    await asyncio.sleep(0.05)
    # 完成后必须 discard，否则常驻进程里这个集合只增不减
    assert len(en._background_tasks) == len(before)


@pytest.mark.asyncio
async def test_notify_task_terminal_skips_without_email_or_owner(smtp_on):
    task = SimpleNamespace(id="task-2", title="x", owner_id="u2")
    assert await en.notify_task_terminal(_FakeDB(""), task, "failed") is False
    task_no_owner = SimpleNamespace(id="task-3", title="x", owner_id=None)
    assert await en.notify_task_terminal(_FakeDB("a@b.com"), task_no_owner, "completed") is False


@pytest.mark.asyncio
async def test_notify_task_terminal_disabled_returns_false(smtp_off):
    task = SimpleNamespace(id="task-4", title="x", owner_id="u1")
    assert await en.notify_task_terminal(_FakeDB("a@b.com"), task, "completed") is False
