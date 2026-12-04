"""Pro 持久化数据保留期清理。

Outbox、幂等记录与 Checkpoint 都是"执行过程数据"：没有保留策略时只会单向
增长，最终拖慢 Relay 扫描与恢复查询。这里按 settings 的保留天数清理：

- idempotency_records：已过期的记录（expires_at < now）；
- outbox_events：已发布/已失败且超过保留期的行；
- pro_checkpoints：超过保留期未更新的图状态（任务事实仍在 Task/SubTask）。

多副本 API 下用 Redis leader 锁保证同一时刻只有一个进程执行。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import delete, func, select

from app.config import settings
from app.models.pro import IdempotencyRecord, OutboxEvent, ProCheckpoint

PRO_RETENTION_LOCK = "maintenance:pro_retention"


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def purge_pro_data(*, session_factory=None, dry_run: bool = False) -> dict:
    if session_factory is None:
        from app.db import async_session as session_factory

    now = _utcnow_naive()
    stats = {
        "idempotency_deleted": 0,
        "outbox_deleted": 0,
        "checkpoints_deleted": 0,
        "dry_run": dry_run,
    }

    idem_days = int(settings.pro_idempotency_retention_days or 0)
    outbox_days = int(settings.pro_outbox_retention_days or 0)
    checkpoint_days = int(settings.pro_checkpoint_retention_days or 0)

    async with session_factory() as db:
        if idem_days > 0:
            where = [IdempotencyRecord.expires_at.is_not(None), IdempotencyRecord.expires_at < now]
            if dry_run:
                stats["idempotency_deleted"] = (
                    await db.execute(select(func.count()).select_from(IdempotencyRecord).where(*where))
                ).scalar() or 0
            else:
                result = await db.execute(delete(IdempotencyRecord).where(*where))
                stats["idempotency_deleted"] = result.rowcount or 0

        if outbox_days > 0:
            cutoff = now - timedelta(days=outbox_days)
            where = [
                OutboxEvent.status.in_(("published", "failed")),
                OutboxEvent.created_at < cutoff,
            ]
            if dry_run:
                stats["outbox_deleted"] = (
                    await db.execute(select(func.count()).select_from(OutboxEvent).where(*where))
                ).scalar() or 0
            else:
                result = await db.execute(delete(OutboxEvent).where(*where))
                stats["outbox_deleted"] = result.rowcount or 0

        if checkpoint_days > 0:
            cutoff = now - timedelta(days=checkpoint_days)
            if dry_run:
                stats["checkpoints_deleted"] = (
                    await db.execute(
                        select(func.count()).select_from(ProCheckpoint).where(
                            ProCheckpoint.updated_at < cutoff
                        )
                    )
                ).scalar() or 0
            else:
                result = await db.execute(
                    delete(ProCheckpoint).where(ProCheckpoint.updated_at < cutoff)
                )
                stats["checkpoints_deleted"] = result.rowcount or 0

        if not dry_run:
            await db.commit()

    return stats


async def run_pro_retention() -> dict:
    """周期性清理入口：多 worker 下只让一个进程执行。"""
    if not settings.pro_retention_enabled:
        return {}

    from app.core.redis_client import acquire_lock, release_lock

    token = await acquire_lock(PRO_RETENTION_LOCK, ttl_seconds=3600, retry_times=0)
    if token is None:
        return {}
    try:
        stats = await purge_pro_data()
    finally:
        await release_lock(PRO_RETENTION_LOCK, token)

    if any(stats.get(k) for k in ("idempotency_deleted", "outbox_deleted", "checkpoints_deleted")):
        logger.info(
            "[Maintenance] Pro 数据清理：幂等记录 "
            f"{stats['idempotency_deleted']} 条、Outbox {stats['outbox_deleted']} 条、"
            f"Checkpoint {stats['checkpoints_deleted']} 条"
        )
    return stats
