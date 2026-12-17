"""messages 表维护：按时间保留 + 单会话条数上限。

messages 是 IoA 协议审计日志：每个 REQUEST / INFORM / LLM 调用都会落一条，
一个任务跑下来就是几十上百行。没有清理的话这张表只会单向增长，最终拖慢
`GET /messages?session_id=...` 与备份。这里做两件互不冲突的事：

1. **按时间清理**：删掉 `timestamp < now - retention_days` 的历史。
   分批删除（每批 `message_cleanup_batch` 条）避免一次性长事务长时间占表锁。
2. **按会话封顶**：单个 session（= 单个 task）只保留最新 N 条。
   长任务 / 大量重试会在一个会话里堆到上千条，靠"按时间"清不掉（都还新）。

两条保护：
- 正在 pending/running 的任务对应会话**不参与封顶**，避免把正在进行的协议
  日志删掉（前端执行详情会突然变空）。
- 多 worker 部署时用 Redis 锁保证同一时刻只有一个进程在清理。

可验证性：清理 0 条与不跑清理在日志上必须可区分，看不出
"保留 365 天"和"忘记配置"的区别。每次清理都输出一份扫描报告
（库内总量 / 最老消息 / 待删条数 / 阈值），并支持 dry-run 只报数不删。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from loguru import logger
from sqlalchemy import delete, func, select

from app.config import settings
from app.core.time_utils import iso_utc, utcnow
from app.models.message import Message
from app.models.task import Task

CLEANUP_LOCK = "maintenance:messages"
UPLOAD_GC_LOCK = "maintenance:uploads"


async def message_stats(
    *,
    session_factory=None,
    retention_days: Optional[int] = None,
    max_per_session: Optional[int] = None,
) -> dict:
    """只读盘点：库里有多少、最老多老、按当前阈值能删多少。

    这是"清理 0 条"的解释器：0 条可能是对的（数据都还没到期），也可能
    是阈值没生效。看这几个数就知道是哪种。
    """
    if session_factory is None:
        from app.db import async_session as session_factory

    days = settings.message_retention_days if retention_days is None else retention_days
    keep = settings.message_max_per_session if max_per_session is None else max_per_session

    async with session_factory() as db:
        total = (await db.execute(select(func.count()).select_from(Message))).scalar() or 0
        oldest, newest = (
            await db.execute(select(func.min(Message.timestamp), func.max(Message.timestamp)))
        ).one()

        cutoff = utcnow() - timedelta(days=days) if days and days > 0 else None
        expired = 0
        if cutoff is not None:
            expired = (
                await db.execute(
                    select(func.count()).select_from(Message).where(Message.timestamp < cutoff)
                )
            ).scalar() or 0

        over_cap = 0
        max_session = 0
        if keep and keep > 0:
            row = (
                await db.execute(
                    select(Message.session_id, func.count().label("n"))
                    .group_by(Message.session_id)
                    .order_by(func.count().desc())
                    .limit(1)
                )
            ).first()
            if row:
                max_session = int(row[1] or 0)
                over_cap = max(0, max_session - keep)

    return {
        "total": int(total),
        "oldest": oldest,
        "newest": newest,
        "retention_days": days,
        "cutoff": cutoff,
        "eligible_by_age": int(expired),
        "max_per_session": keep,
        "largest_session": int(max_session),
        "eligible_by_cap": int(over_cap),
    }


async def purge_messages(
    *,
    session_factory=None,
    retention_days: Optional[int] = None,
    max_per_session: Optional[int] = None,
    batch_size: Optional[int] = None,
    max_sessions: Optional[int] = None,
    dry_run: bool = False,
) -> dict:
    """执行一次清理，返回删除统计。

    参数留空则取 settings；显式传值便于测试与手工运维调用。
    dry_run=True 时只统计不删除（用于验证阈值是否真的生效）。
    """
    if session_factory is None:
        from app.db import async_session as session_factory

    days = settings.message_retention_days if retention_days is None else retention_days
    keep = settings.message_max_per_session if max_per_session is None else max_per_session
    batch = max(1, int(batch_size or settings.message_cleanup_batch))
    max_sess = max(
        0, int(max_sessions if max_sessions is not None
               else settings.message_cleanup_max_sessions)
    )

    stats = {
        "deleted_by_age": 0,
        "deleted_by_cap": 0,
        "sessions_trimmed": 0,
        "scanned": 0,
        "dry_run": dry_run,
    }

    async with session_factory() as db:
        # ── 1. 按时间清理 ──
        if days and days > 0:
            cutoff = utcnow() - timedelta(days=days)
            stats["cutoff"] = iso_utc(cutoff)
            stats["scanned"] = (
                await db.execute(select(func.count()).select_from(Message))
            ).scalar() or 0

            if dry_run:
                stats["deleted_by_age"] = (
                    await db.execute(
                        select(func.count()).select_from(Message)
                        .where(Message.timestamp < cutoff)
                    )
                ).scalar() or 0
            else:
                while True:
                    ids = (
                        await db.execute(
                            select(Message.id)
                            .where(Message.timestamp < cutoff)
                            .limit(batch)
                        )
                    ).scalars().all()
                    if not ids:
                        break
                    result = await db.execute(delete(Message).where(Message.id.in_(ids)))
                    await db.commit()
                    deleted = result.rowcount or 0
                    stats["deleted_by_age"] += deleted
                    if deleted == 0:  # pragma: no cover - 并发删除导致的空批
                        # 并发删除导致这一批已被清掉，避免死循环
                        break

        # ── 2. 按会话封顶 ──
        if keep and keep > 0 and max_sess > 0:
            active_tasks = select(Task.id).where(Task.status.in_(("pending", "running")))
            hottest = (
                await db.execute(
                    select(Message.session_id, func.count().label("n"))
                    .where(Message.session_id.notin_(active_tasks))
                    .group_by(Message.session_id)
                    .having(func.count() > keep)
                    .order_by(func.count().desc())
                    .limit(max_sess)
                )
            ).all()
            for session_id, count in hottest:
                to_delete = int(count) - keep
                if dry_run:
                    stats["deleted_by_cap"] += max(0, to_delete)
                    stats["sessions_trimmed"] += 1
                    continue
                keep_ids = (
                    select(Message.id)
                    .where(Message.session_id == session_id)
                    .order_by(Message.timestamp.desc(), Message.id.desc())
                    .limit(keep)
                )
                result = await db.execute(
                    delete(Message).where(
                        Message.session_id == session_id,
                        Message.id.notin_(keep_ids),
                    )
                )
                await db.commit()
                deleted = result.rowcount or 0
                if deleted:
                    stats["deleted_by_cap"] += deleted
                    stats["sessions_trimmed"] += 1

    return stats


async def purge_refresh_tokens(
    *,
    session_factory=None,
    retention_days: Optional[int] = None,
    dry_run: bool = False,
) -> dict:
    """清理 refresh_tokens：已过期的行 + 已撤销且超过保留期的行。

    每次登录与刷新都会 insert 一行，代码里没有其它删除路径；不清理时这张表
    会随登录次数单向增长，最终拖慢按 token 的查询与备份。保留期只作用于
    "已撤销"的行：仍然有效的令牌无论多老都不能删。
    """
    from app.models.refresh_token import RefreshToken

    if session_factory is None:
        from app.db import async_session as session_factory

    days = (
        settings.refresh_token_retention_days
        if retention_days is None
        else retention_days
    )
    now = utcnow()
    stats = {"expired": 0, "stale_revoked": 0, "dry_run": dry_run}

    async with session_factory() as db:
        expired_ids = (
            await db.execute(
                select(RefreshToken.id).where(RefreshToken.expires_at < now)
            )
        ).scalars().all()
        stale_ids: list[str] = []
        if days and days > 0:
            cutoff = now - timedelta(days=int(days))
            stale_ids = (
                await db.execute(
                    select(RefreshToken.id).where(
                        RefreshToken.revoked.is_(True),
                        RefreshToken.expires_at >= now,
                        RefreshToken.created_at < cutoff,
                    )
                )
            ).scalars().all()

        stats["expired"] = len(expired_ids)
        stats["stale_revoked"] = len(stale_ids)
        if dry_run or not (expired_ids or stale_ids):
            return stats

        if expired_ids:
            await db.execute(delete(RefreshToken).where(RefreshToken.id.in_(expired_ids)))
        if stale_ids:
            await db.execute(delete(RefreshToken).where(RefreshToken.id.in_(stale_ids)))
        await db.commit()

    return stats


async def run_message_cleanup() -> dict:
    """周期性清理入口：多 worker 下只让一个进程动手。

    锁 TTL 取清理周期，避免持有者崩溃后锁永远不释放；持有者本来就在一个周期
    内完成清理，重复执行也不会出问题（删除都是幂等的）。
    """
    if not settings.message_cleanup_enabled:
        logger.debug("[Maintenance] messages 清理已关闭（MESSAGE_CLEANUP_ENABLED=false）")
        return {}

    from app.core.redis_client import acquire_lock, release_lock

    interval = max(60, settings.message_cleanup_interval)
    token = await acquire_lock(CLEANUP_LOCK, ttl_seconds=interval, retry_times=0)
    if token is None:
        # 别的 worker 正在清理，本次跳过
        logger.debug("[Maintenance] 另一个 worker 正在清理 messages，本次跳过")
        return {}

    try:
        stats = await purge_messages()
    finally:
        await release_lock(CLEANUP_LOCK, token)

    # 无论删没删都打一行：删除 0 条到底是"没有到期数据"还是"清理没生效"，
    # 只能靠扫描量 + 阈值说清楚。这行日志就是证据。
    logger.info(
        f"[Maintenance] messages 清理完成：扫描 {stats.get('scanned', 0)} 条，"
        f"阈值 {settings.message_retention_days} 天"
        f"（cutoff={stats.get('cutoff', '-')}），"
        f"过期删除 {stats['deleted_by_age']} 条，"
        f"超单会话 {settings.message_max_per_session} 条删除 {stats['deleted_by_cap']} 条"
        f"（{stats['sessions_trimmed']} 个会话）"
    )
    return stats


async def purge_stale_upload_sessions(
    *,
    session_factory=None,
    ttl_hours: Optional[int] = None,
    dry_run: bool = False,
) -> dict:
    """分片上传会话 GC：清理超时未完成的会话与其孤儿分片目录。

    用户中途关页 / 断网后，`uploading` 会话行与 `uploads/chunks/{id}/` 目录
    会永久留存：会话行拖慢查询，分片可能占满磁盘。这里把"更新时间早于
    TTL 且仍处于 uploading"的会话连同分片目录一起清掉；completed/aborted
    行只是记录（aborted 的分片已在 abort 时删除），不做删除。
    """
    import asyncio
    import shutil

    from app.core.paths import uploads_root
    from app.models.upload_session import UploadSession

    if session_factory is None:
        from app.db import async_session as session_factory

    hours = settings.upload_session_ttl_hours if ttl_hours is None else ttl_hours
    stats = {"removed_sessions": 0, "removed_chunk_dirs": 0, "dry_run": dry_run}
    if hours is None or hours <= 0:
        return stats

    cutoff = utcnow() - timedelta(hours=max(1, int(hours)))
    stats["cutoff"] = iso_utc(cutoff)

    async with session_factory() as db:
        stale = (
            await db.execute(
                select(UploadSession).where(
                    UploadSession.status == "uploading",
                    UploadSession.updated_at < cutoff,
                )
            )
        ).scalars().all()
        stats["scanned"] = len(stale)
        if dry_run:
            return stats

        stale_ids = [s.id for s in stale]
        if stale_ids:
            await db.execute(
                delete(UploadSession).where(UploadSession.id.in_(stale_ids))
            )
            await db.commit()
            stats["removed_sessions"] = len(stale_ids)

    # 目录清理放到库事务之外：失败只少删一个目录，不影响下一轮
    chunks_root = uploads_root() / "chunks"
    for session_id in stale_ids:
        chunk_dir = chunks_root / session_id
        if chunk_dir.exists():
            await asyncio.to_thread(shutil.rmtree, chunk_dir, True)
            stats["removed_chunk_dirs"] += 1

    return stats


_LAST_UPLOAD_GC = {"monotonic": 0.0}


async def run_upload_gc() -> dict:
    """周期性上传 GC 入口：Redis 锁保证多 worker 下只有一个进程动手。

    实际节奏由本函数按 settings.upload_gc_interval 自行限频（外部循环
    以 message_cleanup_interval 为节拍驱动）：距上次尝试不足间隔时直接
    返回，这样 upload_gc_interval 才是真实的 GC 周期，而不是只决定锁 TTL。
    """
    import time

    if not settings.upload_gc_enabled:
        return {}

    interval = max(60, settings.upload_gc_interval)
    now = time.monotonic()
    if now - _LAST_UPLOAD_GC["monotonic"] < interval:
        return {}

    from app.core.redis_client import acquire_lock, release_lock

    token = await acquire_lock(UPLOAD_GC_LOCK, ttl_seconds=interval, retry_times=0)
    # 无论锁是否拿到（拿不到说明别的 worker 刚做过），都推进节拍
    _LAST_UPLOAD_GC["monotonic"] = now
    if token is None:
        return {}

    try:
        stats = await purge_stale_upload_sessions()
    finally:
        await release_lock(UPLOAD_GC_LOCK, token)

    if stats.get("scanned"):
        logger.info(
            f"[Maintenance] 上传会话 GC：扫描 {stats['scanned']} 个超时 uploading 会话"
            f"（TTL {settings.upload_session_ttl_hours}h，cutoff={stats.get('cutoff', '-')}），"
            f"删除会话 {stats['removed_sessions']} 个、分片目录 {stats['removed_chunk_dirs']} 个"
        )
    return stats


# ── 审计日志保留期清理 ────────────────────────────────────────────

AUDIT_PURGE_LOCK = "maintenance:audit_purge"
_LAST_AUDIT_PURGE = {"monotonic": 0.0}


async def run_audit_purge(*, days: Optional[int] = None, force: bool = False) -> dict:
    """按 ``AUDIT_RETENTION_DAYS`` 截断最旧的审计日志并推进校验锚点。

    在此之前 ``audit_retention_days`` 只是一个没人读的配置：只有管理员手动
    调 ``POST /audit-logs/purge`` 才会删，保留期承诺实际上不成立。这里把它
    接进后台循环：多 worker 用 Redis 锁串行化，按 ``audit_purge_interval_seconds``
    自行限频，``force=True`` 供运维脚本/测试跳过节拍。
    """
    import time

    if not settings.audit_purge_enabled and not force:
        return {}

    retention = settings.audit_retention_days if days is None else days
    try:
        retention = int(retention)
    except (TypeError, ValueError):
        retention = 0
    if retention <= 0:
        logger.debug("[Maintenance] 审计保留期 <=0，跳过清理（AUDIT_RETENTION_DAYS）")
        return {}

    interval = max(300, int(settings.audit_purge_interval_seconds))
    now = time.monotonic()
    if not force and now - _LAST_AUDIT_PURGE["monotonic"] < interval:
        return {}

    from app.core.redis_client import acquire_lock, release_lock

    token = await acquire_lock(AUDIT_PURGE_LOCK, ttl_seconds=interval, retry_times=0)
    _LAST_AUDIT_PURGE["monotonic"] = now
    if token is None:
        return {}

    try:
        from app.db import async_session as session_factory
        from app.services import audit_chain

        async with session_factory() as db:
            result = await audit_chain.purge_old(db, retention)
    finally:
        await release_lock(AUDIT_PURGE_LOCK, token)

    # 与 messages 清理一样：删 0 条也要留一行，否则"保留期生效"和"任务没跑"
    # 在日志上完全一样。
    logger.info(
        f"[Maintenance] 审计日志清理完成：保留 {retention} 天，"
        f"删除 {result.get('deleted', 0)} 条，新锚点 {result.get('anchor') or '-'}"
    )
    return result
