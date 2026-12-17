"""成本计量与租户预算闸门。

三件事，缺一不可：

1. **记账**：每次模型调用落一行 ``llm_usage_records``（token + 金额快照）；
2. **限额**：调用前按 ``owner_id`` 校验当月累计金额，超额直接拒绝（硬配额，
   不是"事后提醒"）；
3. **汇总**：给运维/答辩一个可核对的月度视图（按模型、按天）。

Redis 只做当月累计的**加速器**，PostgreSQL 才是事实源：Redis 里读不到或报错时
回落到 ``SUM(amount)`` 聚合，所以"Redis 挂了"不会变成"预算失效"。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from app.core.llm_pricing import cost_of
from app.core.observability import log_swallowed
from app.core.time_utils import iso_utc
from app.models.billing import LLMUsageRecord, TenantBudget

MTD_PREFIX = "llm:usage:mtd"


class BudgetExceeded(Exception):
    """当月预算已用尽。调用方应把它翻译成 402/429，而不是 500。"""

    def __init__(self, owner_id: str | None, limit: Decimal, used: Decimal):
        self.owner_id = owner_id
        self.limit = limit
        self.used = used
        super().__init__(
            f"本月模型调用预算已用尽（已用 {used} / 上限 {limit}，owner={owner_id or '-'}）"
        )


@dataclass(frozen=True)
class BudgetState:
    owner_id: str | None
    limit: Decimal | None
    used: Decimal
    remaining: Decimal | None
    allowed: bool


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def month_start(now: datetime | None = None) -> datetime:
    """当月 1 日 00:00（naive UTC），与全库时间口径一致。"""
    current = now or _utcnow()
    return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_key(now: datetime | None = None) -> str:
    return month_start(now).strftime("%Y-%m")


def mtd_key(owner_id: str | None, month: str) -> str:
    return f"{MTD_PREFIX}:{owner_id or 'anonymous'}:{month}"


def as_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    if isinstance(value, (bytes, bytearray)):
        # redis-py 默认返回 bytes；不先解码会让 Decimal 解析失败、计数器静默失效
        value = bytes(value).decode()
    return Decimal(str(value))


async def get_budget(db, owner_id: str | None) -> TenantBudget | None:
    if not owner_id:
        return None
    return (
        await db.execute(select(TenantBudget).where(TenantBudget.owner_id == owner_id))
    ).scalars().first()


async def month_spend(
    db, owner_id: str | None, *, redis=None, now: datetime | None = None
) -> Decimal:
    """当月累计金额：优先 Redis 计数器，缺失/故障时回落数据库聚合。"""
    moment = now or _utcnow()
    month = month_key(moment)
    if redis is not None:
        try:
            raw = await redis.get(mtd_key(owner_id, month))
            if raw is not None:
                return as_decimal(raw)
        except Exception as exc:  # noqa: BLE001 - 计数器不可用就回源，不能因此拒服务
            log_swallowed(__name__, "mtd_counter_get", exc, level="debug")

    stmt = select(func.coalesce(func.sum(LLMUsageRecord.amount), 0)).where(
        LLMUsageRecord.created_at >= month_start(moment)
    )
    if owner_id:
        stmt = stmt.where(LLMUsageRecord.owner_id == owner_id)
    else:
        stmt = stmt.where(LLMUsageRecord.owner_id.is_(None))
    return as_decimal((await db.execute(stmt)).scalar())


async def budget_state(
    db, owner_id: str | None, *, redis=None, now: datetime | None = None
) -> BudgetState:
    """当前预算状态。``limit`` 为 None 表示不限（未配置或已停用）。"""
    budget = await get_budget(db, owner_id)
    limit: Decimal | None = None
    if budget is not None and budget.enabled:
        configured = as_decimal(budget.monthly_limit)
        if configured > 0:
            limit = configured
    used = await month_spend(db, owner_id, redis=redis, now=now)
    if limit is None:
        return BudgetState(owner_id, None, used, None, True)
    remaining = limit - used
    return BudgetState(owner_id, limit, used, remaining, used < limit)


async def check_budget(
    db, owner_id: str | None, *, redis=None, now: datetime | None = None
) -> BudgetState:
    """调用前的硬门禁：超额抛 ``BudgetExceeded``。"""
    state = await budget_state(db, owner_id, redis=redis, now=now)
    if not state.allowed:
        raise BudgetExceeded(owner_id, state.limit or Decimal("0"), state.used)
    return state


async def record_usage(
    db,
    *,
    owner_id: str | None,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    agent_id: str | None = None,
    task_id: str | None = None,
    profile: str = "flash",
    source: str = "provider",
    redis=None,
    now: datetime | None = None,
) -> LLMUsageRecord:
    """记一笔用量。金额按**调用当时**的价表快照写入，后续调价不影响历史。"""
    moment = now or _utcnow()
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    amount = cost_of(model, prompt, completion)
    record = LLMUsageRecord(
        owner_id=owner_id,
        agent_id=agent_id,
        task_id=task_id,
        model=model,
        profile=profile,
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        amount=amount,
        source=source,
        billed_at=moment,
    )
    db.add(record)
    await db.flush()

    if redis is not None:
        key = mtd_key(owner_id, month_key(moment))
        try:
            await redis.incrbyfloat(key, float(amount))
            # 计数器跨月自然过期：多留 1 天，避免月初边界上的时钟抖动
            await redis.expire(key, 32 * 86400)
        except Exception as exc:  # noqa: BLE001 - 记账已落库，计数器失败只降级
            log_swallowed(__name__, "mtd_counter_incr", exc, level="debug")
    return record


async def usage_summary(
    db,
    *,
    owner_id: str | None = None,
    days: int = 30,
    now: datetime | None = None,
) -> dict:
    """窗口内的用量汇总：总量 + 按模型 + 按天。"""
    moment = now or _utcnow()
    span = max(1, int(days or 1))
    since = moment - timedelta(days=span)

    base = select(
        func.count(LLMUsageRecord.id),
        func.coalesce(func.sum(LLMUsageRecord.amount), 0),
        func.coalesce(func.sum(LLMUsageRecord.prompt_tokens), 0),
        func.coalesce(func.sum(LLMUsageRecord.completion_tokens), 0),
    ).where(LLMUsageRecord.created_at >= since)
    by_model_stmt = (
        select(
            LLMUsageRecord.model,
            func.count(LLMUsageRecord.id),
            func.coalesce(func.sum(LLMUsageRecord.amount), 0),
            func.coalesce(func.sum(LLMUsageRecord.total_tokens), 0),
        )
        .where(LLMUsageRecord.created_at >= since)
        .group_by(LLMUsageRecord.model)
        .order_by(func.sum(LLMUsageRecord.amount).desc())
    )
    by_day_stmt = (
        select(
            func.date(LLMUsageRecord.created_at),
            func.count(LLMUsageRecord.id),
            func.coalesce(func.sum(LLMUsageRecord.amount), 0),
        )
        .where(LLMUsageRecord.created_at >= since)
        .group_by(func.date(LLMUsageRecord.created_at))
        .order_by(func.date(LLMUsageRecord.created_at))
    )
    if owner_id:
        base = base.where(LLMUsageRecord.owner_id == owner_id)
        by_model_stmt = by_model_stmt.where(LLMUsageRecord.owner_id == owner_id)
        by_day_stmt = by_day_stmt.where(LLMUsageRecord.owner_id == owner_id)

    calls, amount, prompt_tokens, completion_tokens = (await db.execute(base)).one()
    by_model = [
        {
            "model": str(model),
            "calls": int(count),
            "amount": float(as_decimal(sum_amount)),
            "tokens": int(tokens),
        }
        for model, count, sum_amount, tokens in (await db.execute(by_model_stmt)).all()
    ]
    by_day = [
        {
            "date": str(day),
            "calls": int(count),
            "amount": float(as_decimal(sum_amount)),
        }
        for day, count, sum_amount in (await db.execute(by_day_stmt)).all()
    ]
    return {
        "owner_id": owner_id,
        "days": span,
        "since": iso_utc(since),
        "calls": int(calls or 0),
        "amount": float(as_decimal(amount)),
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "by_model": by_model,
        "by_day": by_day,
    }


def state_to_dict(state: BudgetState) -> dict:
    """把预算状态转成可直接进 JSON 的结构（Decimal 不能直接序列化）。"""
    return {
        "owner_id": state.owner_id,
        "limit": float(state.limit) if state.limit is not None else None,
        "used": float(state.used),
        "remaining": float(state.remaining) if state.remaining is not None else None,
        "allowed": state.allowed,
    }
