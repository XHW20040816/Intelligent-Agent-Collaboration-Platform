"""告警规则通道：阈值判定 → 冷却去重 → 多通道投递 → 事件落库。

与"指标端点"的分工：``/ops/metrics`` 是**拉**（巡检脚本去抓），本模块是**推**
（规则命中就发出去）。两者共用同一份快照，所以规则里写的指标路径与指标端点返回
的结构一一对应，不会出现"面板上有、告警里没有"。

三条硬约束：
- 告警是旁路：判定/投递的任何异常都不许冒泡到业务请求；
- 同一条规则在冷却窗口内只发一次（Redis ``SET NX EX`` 做闸门，故障时 fail-open，
  宁可重复提醒也不要静默失效）；
- 每个通道的投递结果都落到 ``alert_events.notified``，避免"以为发了其实没发"。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Sequence

import httpx
from sqlalchemy import func, select

from app.config import settings
from app.core.observability import log_swallowed
from app.core.time_utils import iso_utc
from app.models.alert import AlertEvent, AlertRule

COOLDOWN_PREFIX = "alert:cooldown:"
_COMPARATORS = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}

# 开箱即用的三条规则：覆盖"任务堆积""跨档隔离失效""异常被大量吞掉"，
# 都是这套系统里出过问题、且看指标就能发现的类型。
DEFAULT_RULE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "outbox_pending_backlog",
        "metric": "outbox.by_status.pending",
        "comparator": ">",
        "threshold": 50,
        "severity": "warning",
        "channels": ["email"],
        "on_call": [],
        "cooldown_seconds": 1800,
        "note": "Outbox 待发布事件堆积，Relay 可能停摆",
    },
    {
        "name": "cross_profile_violation",
        "metric": "cross_profile_violations",
        "comparator": ">",
        "threshold": 0,
        "severity": "critical",
        "channels": ["email", "webhook"],
        "on_call": [],
        "cooldown_seconds": 600,
        "note": "非 Pro 任务进入 Pro 事件流，跨档隔离失效",
    },
    {
        "name": "swallowed_exception_burst",
        "metric": "swallowed_exceptions_total",
        "comparator": ">",
        "threshold": 20,
        "severity": "warning",
        "channels": ["email"],
        "on_call": [],
        "cooldown_seconds": 3600,
        "note": "被吞异常计数偏高，排查是否有组件持续失败",
    },
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class FiringAlert:
    rule_name: str
    metric: str
    value: float
    threshold: float
    comparator: str
    severity: str
    channels: tuple[str, ...]
    on_call: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "rule": self.rule_name,
            "metric": self.metric,
            "value": self.value,
            "threshold": self.threshold,
            "comparator": self.comparator,
            "severity": self.severity,
            "channels": list(self.channels),
        }


def dig(snapshot: dict, dotted: str) -> Any | None:
    """按点号路径取值；中间层不是 dict 或键不存在都返回 None。"""
    current: Any = snapshot
    for part in (dotted or "").split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    return None


def compare(value: float, comparator: str, threshold: float) -> bool:
    """未知比较符按"不成立"处理：宁可漏报，也不要因一条坏规则把告警通道打爆。"""
    op = _COMPARATORS.get(comparator)
    if op is None:
        return False
    return bool(op(value, threshold))


def evaluate_rules(rules: Iterable[AlertRule], snapshot: dict) -> list[FiringAlert]:
    """纯函数式判定：不碰数据库、不发通知，方便单测与回放。"""
    firing: list[FiringAlert] = []
    for rule in rules:
        if not rule.enabled:
            continue
        number = _as_number(dig(snapshot, rule.metric))
        if number is None:
            continue
        threshold = float(rule.threshold or 0.0)
        if not compare(number, str(rule.comparator or ">"), threshold):
            continue
        firing.append(
            FiringAlert(
                rule_name=str(rule.name),
                metric=str(rule.metric),
                value=number,
                threshold=threshold,
                comparator=str(rule.comparator or ">"),
                severity=str(rule.severity or "warning"),
                channels=tuple(rule.channels or ()),
                on_call=tuple(rule.on_call or ()),
            )
        )
    return firing


def render_message(alert: FiringAlert, fired_at: datetime | None = None) -> tuple[str, str]:
    moment = iso_utc(fired_at or _utcnow())
    subject = f"[IACP 告警][{alert.severity}] {alert.rule_name}: {alert.metric} {alert.comparator} {alert.threshold}"
    body = (
        f"时间: {moment}\n"
        f"规则: {alert.rule_name}\n"
        f"指标: {alert.metric} = {alert.value}（阈值 {alert.comparator} {alert.threshold}）\n"
        f"级别: {alert.severity}\n"
        f"值班接收: {', '.join(alert.on_call) or '（未配置，仅落库）'}\n"
    )
    return subject, body


async def ensure_default_rules(db) -> int:
    """规则表为空时写入默认规则；返回本次新增条数（幂等）。"""
    existing = (await db.execute(select(func.count(AlertRule.id)))).scalar() or 0
    if existing:
        return 0
    for spec in DEFAULT_RULE_SPECS:
        db.add(AlertRule(**spec))
    await db.flush()
    return len(DEFAULT_RULE_SPECS)


async def _acquire_cooldown(redis, rule_name: str, cooldown_seconds: int) -> bool:
    """冷却闸门：True 表示可以发。Redis 不可用/未配置时 fail-open。"""
    if int(cooldown_seconds or 0) <= 0:
        return True
    if redis is None:
        return True
    try:
        acquired = await redis.set(
            f"{COOLDOWN_PREFIX}{rule_name}", "1", nx=True, ex=int(cooldown_seconds)
        )
        return bool(acquired)
    except Exception as exc:  # noqa: BLE001 - 去重故障不应导致告警静默
        log_swallowed(__name__, "cooldown_acquire", exc, level="warning")
        return True


async def _post_webhook(url: str, payload: dict) -> bool:
    """默认 webhook 投递：只认 http(s)，5xx/超时都算失败但不抛。"""
    if not url.startswith(("http://", "https://")):
        return False
    try:
        async with httpx.AsyncClient(timeout=settings.alert_webhook_timeout_seconds) as client:
            response = await client.post(url, json=payload)
        return 200 <= response.status_code < 300
    except Exception as exc:  # noqa: BLE001 - 投递失败只记日志
        log_swallowed(__name__, "webhook_post", exc, level="warning")
        return False


async def _default_email_send(to: str, subject: str, body: str) -> bool:
    from app.services.email_notifier import email_enabled, is_valid_email, send_email

    if not settings.alert_email_enabled or not email_enabled() or not is_valid_email(to):
        return False
    try:
        return bool(await send_email(to, subject, body, category="alert"))
    except TypeError:
        # send_email 的历史签名没有 category 参数时回退调用
        return bool(await send_email(to, subject, body))
    except Exception as exc:  # noqa: BLE001
        log_swallowed(__name__, "alert_email", exc, level="warning")
        return False


async def dispatch_alerts(
    db,
    alerts: Sequence[FiringAlert],
    *,
    redis=None,
    email_send: Callable[[str, str, str], Awaitable[bool]] | None = None,
    webhook_post: Callable[[str, dict], Awaitable[bool]] | None = None,
    now: datetime | None = None,
) -> dict:
    """逐条投递并落事件；返回本次汇总。"""
    moment = now or _utcnow()
    send_mail = email_send or _default_email_send
    post_hook = webhook_post or _post_webhook

    suppressed = 0
    delivered = 0
    failed = 0
    alerts_out: list[dict] = []
    event_ids: list[str] = []

    for alert in alerts:
        rule = (
            await db.execute(select(AlertRule).where(AlertRule.name == alert.rule_name))
        ).scalars().first()
        cooldown = int(getattr(rule, "cooldown_seconds", 0) or 0) if rule else 0
        if not await _acquire_cooldown(redis, alert.rule_name, cooldown):
            suppressed += 1
            alerts_out.append({**alert.to_dict(), "status": "suppressed"})
            continue

        subject, body = render_message(alert, moment)
        notified = 0
        for channel in alert.channels:
            # on_call 是一张"联系人/接收端"清单，通道只认自己能投的条目：
            # 邮件通道跳过 URL，webhook 通道跳过邮箱，否则会把告警发到错误的地方。
            if channel == "email":
                for address in alert.on_call:
                    if "@" not in address:
                        continue
                    if await send_mail(address, subject, body):
                        notified += 1
            elif channel == "webhook":
                payload = {**alert.to_dict(), "fired_at": moment, "message": body}
                for url in alert.on_call:
                    if not url.startswith(("http://", "https://")):
                        continue
                    if await post_hook(url, payload):
                        notified += 1
        if notified:
            delivered += 1
        else:
            failed += 1

        event = AlertEvent(
            rule_name=alert.rule_name,
            severity=alert.severity,
            metric=alert.metric,
            value=alert.value,
            threshold=alert.threshold,
            status="firing",
            notified=notified,
            detail={"comparator": alert.comparator, "channels": list(alert.channels)},
            fired_at=moment,
        )
        db.add(event)
        await db.flush()
        event_ids.append(str(event.id))
        alerts_out.append({**alert.to_dict(), "status": "firing", "notified": notified})

    return {
        "evaluated": len(alerts),
        "delivered": delivered,
        "failed_delivery": failed,
        "suppressed": suppressed,
        "events": event_ids,
        "alerts": alerts_out,
        "at": moment,
    }


async def evaluate_and_dispatch(
    db,
    snapshot: dict,
    *,
    redis=None,
    email_send: Callable[[str, str, str], Awaitable[bool]] | None = None,
    webhook_post: Callable[[str, dict], Awaitable[bool]] | None = None,
    now: datetime | None = None,
) -> dict:
    """从快照判定全部规则并投递（``/ops/alerts/evaluate`` 的实现）。"""
    await ensure_default_rules(db)
    rules = (await db.execute(select(AlertRule))).scalars().all()
    firing = evaluate_rules(rules, snapshot)
    result = await dispatch_alerts(
        db, firing, redis=redis, email_send=email_send, webhook_post=webhook_post, now=now
    )
    result["rules_total"] = len(rules)
    return result
