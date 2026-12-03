# -*- coding: utf-8 -*-
"""邮件通知链路本机联调：真实 smtplib → aiosmtpd 调试服务器 → 投递留痕。

不依赖外部邮件服务商，在本机完成"配置生效 → 真实 SMTP 投递 → 落盘收信 →
email_delivery_log 记录 sent"的全链路验证，可作为服务商接入前的验收工具。

用法（在 iacp/backend 下，需要本地 Redis 与数据库）：
    python scripts/verify_email_pipeline.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.config import settings
from app.core.redis_client import _pool, _pubsub, _pubsub_pool
from app.services import email_notifier as en

SMTP_PORT = 8025
RECEIVED: list = []


async def _start_debug_smtp() -> None:
    from aiosmtpd.controller import Controller
    from aiosmtpd.handlers import Message as MessageHandler
    from email.message import Message

    class _Store(MessageHandler):
        def handle_message(self, message: Message) -> None:
            RECEIVED.append(message)

    controller = Controller(_Store(), hostname="127.0.0.1", port=SMTP_PORT)
    controller.start()
    print(f"[1] aiosmtpd 调试服务器已启动 127.0.0.1:{SMTP_PORT}")
    return controller


async def main() -> int:
    # ── 配置：模拟管理员真实配置的本地 SMTP ──
    settings.notify_email_enabled = True
    settings.smtp_enabled = True
    settings.smtp_host = "127.0.0.1"
    settings.smtp_port = SMTP_PORT
    settings.smtp_use_ssl = False
    settings.smtp_start_tls = False
    settings.smtp_from = "iacp@local.test"
    settings.smtp_timeout = 10
    assert en.email_enabled(), "邮件开关未生效"

    controller = await _start_debug_smtp()

    try:
        # ── 触发真实发送（走 smtplib，不是桩） ──
        class _FakeResult:
            def __init__(self, email: str) -> None:
                self._email = email

            def scalar_one_or_none(self):
                return self._email

        class _FakeDB:
            def __init__(self, email: str) -> None:
                self._email = email

            async def execute(self, _stmt):
                return _FakeResult(self._email)

        class _Task:
            id = "verify-email-pipeline"
            title = "邮件链路联调任务"
            owner_id = "local-verify"

        ok = await en.notify_task_terminal(
            _FakeDB("owner@example.test"), _Task(), "completed"
        )
        await asyncio.sleep(0.3)
        print(f"[2] notify_task_terminal 返回: {ok}")

        assert ok is True, "发送未成功"
        assert RECEIVED, "调试服务器未收到任何邮件"
        mail = RECEIVED[-1]
        from email.header import decode_header, make_header

        subject = str(make_header(decode_header(str(mail.get("Subject", "")))))
        assert "邮件链路联调任务" in subject, f"主题不符: {subject}"
        assert "已完成" in subject, f"终态文案缺失: {subject}"
        print(f"[3] 真实收信: From={mail.get('From')} To={mail.get('To')}")
        print(f"    Subject={subject}")

        # ── 投递留痕 ──
        from app.api.deps import async_session
        from app.models.email_delivery import EmailDeliveryLog

        async with async_session() as db:
            row = (
                await db.execute(
                    select(EmailDeliveryLog)
                    .where(EmailDeliveryLog.related_task_id == "verify-email-pipeline")
                    .order_by(EmailDeliveryLog.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
        assert row is not None, "email_delivery_log 未留痕"
        assert row.status == "sent", f"留痕状态异常: {row.status}"
        print(
            f"[4] EmailDeliveryLog: id={row.id[:8]}… status={row.status} "
            f"attempts={row.attempts} to={row.recipient}"
        )
        print("PASS: 邮件通知全链路（配置→真实SMTP投递→收信→留痕）验证通过")
        return 0
    finally:
        controller.stop()
        # 归还测试期间建立的连接，避免跨事件循环残留
        try:
            if _pool is not None:
                await _pool.disconnect()
        except Exception:
            pass
        try:
            if _pubsub_pool is not None:
                await _pubsub_pool.disconnect()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
