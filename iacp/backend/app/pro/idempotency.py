"""Pro 幂等记录：重放/重复消息不产生重复副作用。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pro import IdempotencyRecord


def build_key(execution_id: str, node_id: str, invocation_seq: int = 0) -> str:
    """Agent 幂等键：execution_id + node_id + invocation_seq。"""
    return f"{execution_id}:{node_id}:{invocation_seq}"


def request_hash(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def get_record(db: AsyncSession, key: str) -> IdempotencyRecord | None:
    return (
        await db.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == key)
        )
    ).scalar_one_or_none()


async def begin(
    db: AsyncSession,
    key: str,
    *,
    req_hash: str = "",
    owner_id: str | None = None,
    ttl_days: int = 7,
) -> tuple[IdempotencyRecord | None, bool]:
    """登记处理中。返回 (记录, 是否首次获得执行权)。

    已存在且 status=processing/completed/failed 时返回既有记录、False；
    并发插入冲突时回滚后重读，保证只有一个执行者。
    """
    existing = await get_record(db, key)
    if existing is not None:
        return existing, False

    row = IdempotencyRecord(
        idempotency_key=key,
        request_hash=req_hash,
        status="processing",
        owner_id=owner_id,
        expires_at=_utcnow_naive() + timedelta(days=ttl_days),
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return await get_record(db, key), False
    return row, True


async def complete(
    db: AsyncSession,
    key: str,
    result_ref: dict | None = None,
    *,
    commit: bool = True,
) -> None:
    """标记完成；commit=False 时与调用方的事务一起提交（Pro 节点终态原子化）。"""
    row = await get_record(db, key)
    if row is None:
        return
    row.status = "completed"
    row.result_ref = result_ref or {}
    if commit:
        await db.commit()


async def fail(
    db: AsyncSession,
    key: str,
    error: str = "",
    *,
    commit: bool = True,
) -> None:
    row = await get_record(db, key)
    if row is None:
        return
    row.status = "failed"
    row.result_ref = {"error": error[:500]}
    if commit:
        await db.commit()
