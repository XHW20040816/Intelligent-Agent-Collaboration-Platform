"""任务终态邮件通知。

站内信与浏览器通知依赖用户停留在页面上（WebSocket 断开、浏览器关闭后就收
不到），长时间编排任务在用户离开后完成时需要一个不依赖前端的出口：这里用
SMTP 把终态写入收件箱。

设计要点：
- 默认关闭。未配置 ``SMTP_HOST`` / ``SMTP_FROM`` 时只记一条 debug 日志，
  不尝试连接，也不影响任务状态；
- 发送在 ``asyncio.to_thread`` 中执行，SMTP 的阻塞握手不会卡住事件循环；
- 任何异常（DNS、超时、认证失败、收件人拒绝）都只记 warning 并返回 False，
  邮件是"锦上添花"的旁路，不允许把已成功的任务倒退成 failed。
"""
from __future__ import annotations

import asyncio
import re
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

from loguru import logger

from app.config import settings

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_STATUS_TEXT = {
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
    "canceled": "已取消",
}


def is_valid_email(address: str | None) -> bool:
    return bool(address and _EMAIL_RE.match(address.strip()))


def email_enabled() -> bool:
    """邮件通道是否具备可发送条件（开关 + 主机 + 发件人）。"""
    return bool(
        settings.notify_email_enabled
        and settings.smtp_enabled
        and settings.smtp_host
        and (settings.smtp_from or settings.smtp_username)
    )


def build_task_email(
    title: str,
    status: str,
    task_id: str,
    base_url: str | None = None,
) -> tuple[str, str]:
    """生成任务终态邮件的主题与正文（纯文本，避免 HTML 注入）。"""
    status_text = _STATUS_TEXT.get(status, status)
    subject = f"【IACP】任务{status_text}：{title or task_id[:8]}"
    link = f"{(base_url or settings.frontend_base_url).rstrip('/')}/executions"
    body = "\n".join(
        [
            f"任务「{title or task_id}」{status_text}。",
            "",
            f"任务编号：{task_id}",
            f"当前状态：{status_text}（{status}）",
            f"执行详情：{link}",
            "",
            "该邮件由 IACP 智能体协作平台自动发送，无需回复。",
            "如需关闭，请在个人设置中清空通知邮箱。",
        ]
    )
    return subject, body


def _send_sync(to: str, subject: str, body: str) -> None:
    """阻塞式发送；调用方负责放进线程池。"""
    msg = EmailMessage()
    sender = settings.smtp_from or settings.smtp_username
    msg["From"] = formataddr(("IACP 平台", sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    timeout = max(3, int(settings.smtp_timeout))
    if settings.smtp_use_ssl:
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=timeout
        )
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout)
    try:
        if settings.smtp_start_tls and not settings.smtp_use_ssl:
            client.starttls()
        if settings.smtp_username and settings.smtp_password:
            client.login(settings.smtp_username, settings.smtp_password)
        client.send_message(msg)
    finally:
        try:
            client.quit()
        except Exception:  # pragma: no cover - 关闭连接失败不影响结果
            pass


async def send_email(to: str, subject: str, body: str) -> bool:
    """异步发送一封纯文本邮件；失败只告警，不抛异常。"""
    if not is_valid_email(to):
        logger.debug(f"[Email] 收件人地址无效，跳过：{to!r}")
        return False
    if not email_enabled():
        logger.debug("[Email] 邮件通道未启用或未配置 SMTP，跳过")
        return False
    try:
        await asyncio.to_thread(_send_sync, to.strip(), subject, body)
        logger.info(f"[Email] 已发送任务通知到 {to}")
        return True
    except Exception as exc:
        logger.warning(f"[Email] 发送到 {to} 失败（不影响任务状态）: {exc}")
        return False


async def notify_task_terminal(
    db: Any,
    task: Any,
    status: str,
    base_url: str | None = None,
) -> bool:
    """任务进入终态后给负责人发邮件。

    在同一会话里读一次用户邮箱（此时任务已 commit），再以独立任务发送，
    发送耗时不进入编排主链路。
    """
    if not email_enabled():
        return False
    owner_id = getattr(task, "owner_id", None)
    if not owner_id:
        return False
    try:
        from sqlalchemy import select

        from app.models.user import User

        result = await db.execute(select(User.email).where(User.id == owner_id))
        email = result.scalar_one_or_none() or ""
    except Exception as exc:
        logger.warning(f"[Email] 查询任务负责人邮箱失败: {exc}")
        return False
    if not is_valid_email(email):
        return False

    title = getattr(task, "title", "") or ""
    subject, body = build_task_email(title, status, task.id, base_url)
    # 后台发送：任务协程返回后仍会完成，但不阻塞编排收尾
    asyncio.create_task(send_email(email, subject, body))
    return True
