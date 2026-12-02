"""第 22 轮：messages 清理必须可验证。

"实测清理 0 条"此前无法判断是"数据没到期"还是"清理根本没跑"。这一轮加的是
可观测性：每次清理输出扫描量 + 阈值，且支持 dry-run 只报数不删。

锁定行为：
- dry_run 不删除任何数据，但报出"按当前阈值能删多少"；
- retention_days 生效：超过阈值的才删，没超过的一条不动；
- 单会话封顶只对非活跃任务的会话生效。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.base import Base
from app.models.message import Message
from app.models.task import Task
from app.services.maintenance import message_stats, purge_messages


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _msg(session_id: str, days_ago: float = 0, i: int = 0) -> Message:
    return Message(
        id=str(uuid.uuid4()),
        msg_id=f"m-{uuid.uuid4()}",
        session_id=session_id,
        sender_id="orchestrator-01",
        receiver_id="agent-1",
        performative="REQUEST",
        content={"i": i},
        timestamp=_now() - timedelta(days=days_ago),
    )


async def _session(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'round22.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_dry_run_reports_without_deleting(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add_all([
            _msg("s-1", days_ago=400),
            _msg("s-1", days_ago=200),
            _msg("s-1", days_ago=1),
        ])
        await s.commit()

    async with Session() as s:
        stats = await purge_messages(session_factory=Session, dry_run=True,
                                     retention_days=365, max_per_session=0)
    assert stats["dry_run"] is True
    assert stats["deleted_by_age"] == 1
    assert stats["scanned"] == 3

    async with Session() as s:
        total = len((await s.execute(select(Message))).scalars().all())
    assert total == 3, "dry-run 不能删数据"
    await engine.dispose()


@pytest.mark.asyncio
async def test_apply_deletes_only_expired(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add_all([
            _msg("s-1", days_ago=400),
            _msg("s-1", days_ago=370),
            _msg("s-1", days_ago=30),
        ])
        await s.commit()

    async with Session() as s:
        result = await purge_messages(session_factory=Session, retention_days=365,
                                      max_per_session=0)
    assert result["deleted_by_age"] == 2

    async with Session() as s:
        left = (await s.execute(select(Message))).scalars().all()
    assert len(left) == 1, "未到期的一条必须保留"
    await engine.dispose()


@pytest.mark.asyncio
async def test_retention_zero_disables_age_cleanup(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add_all([_msg("s-1", days_ago=5000)])
        await s.commit()

    async with Session() as s:
        result = await purge_messages(session_factory=Session, retention_days=0,
                                      max_per_session=0)
    assert result["deleted_by_age"] == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_cap_skips_active_task_sessions(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as s:
        # s-active 对应一个正在跑的任务：不能被封顶删掉（前端正在看执行详情）
        s.add(Task(id="s-active", status="running", created_at=_now(), updated_at=_now()))
        s.add_all([_msg("s-active", i=i) for i in range(10)])
        s.add_all([_msg("s-idle", i=i) for i in range(10)])
        await s.commit()

    async with Session() as s:
        result = await purge_messages(session_factory=Session, retention_days=365,
                                      max_per_session=4)
    assert result["deleted_by_cap"] == 6
    assert result["sessions_trimmed"] == 1

    async with Session() as s:
        active = (await s.execute(
            select(func.count()).select_from(Message).where(Message.session_id == "s-active")
        )).scalar()
        idle = (await s.execute(
            select(func.count()).select_from(Message).where(Message.session_id == "s-idle")
        )).scalar()
    assert active == 10
    assert idle == 4
    await engine.dispose()


@pytest.mark.asyncio
async def test_message_stats_explains_zero(tmp_path):
    """"清理 0 条"时，stats 必须能说明原因：库空 / 未到期。"""
    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add_all([_msg("s-1", days_ago=10), _msg("s-1", days_ago=5)])
        await s.commit()

    stats = await message_stats(session_factory=Session, retention_days=365,
                                max_per_session=500)
    assert stats["total"] == 2
    assert stats["eligible_by_age"] == 0
    assert stats["oldest"] is not None
    assert stats["largest_session"] == 2

    (tmp_path / "empty").mkdir()
    empty_engine, EmptySession = await _session(tmp_path / "empty")
    empty = await message_stats(session_factory=EmptySession, retention_days=365)
    assert empty["total"] == 0
    assert empty["oldest"] is None
    await engine.dispose()
    await empty_engine.dispose()
