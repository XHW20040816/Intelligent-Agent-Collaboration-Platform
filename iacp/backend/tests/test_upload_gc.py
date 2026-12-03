"""分片上传会话 GC：超时 uploading 会话与孤儿分片目录的清理。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.paths import uploads_root
from app.models.upload_session import UploadSession
from app.services.maintenance import purge_stale_upload_sessions


@pytest_asyncio.fixture
async def db_factory():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _mk_session(hours_stale: float) -> UploadSession:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return UploadSession(
        id=str(uuid.uuid4()),
        owner_id="gc-user",
        filename=f"stale-{uuid.uuid4().hex[:6]}.zip",
        total_size=1024,
        total_chunks=1,
        chunk_size=1024,
        received_chunks=[0],
        status="uploading",
        created_at=now - timedelta(hours=hours_stale),
        updated_at=now - timedelta(hours=hours_stale),
    )


def _chunk_dir(session_id: str) -> Path:
    d = uploads_root() / "chunks" / session_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "000000.part").write_bytes(b"x")
    return d


@pytest.mark.asyncio
async def test_stale_uploading_session_removed_with_chunks(db_factory):
    stale = _mk_session(hours_stale=48)
    fresh = _mk_session(hours_stale=0.01)  # 刚创建的会话必须保留
    stale_dir = _chunk_dir(stale.id)
    fresh_dir = _chunk_dir(fresh.id)
    async with db_factory() as db:
        db.add_all([stale, fresh])
        await db.commit()

    stats = await purge_stale_upload_sessions(
        session_factory=db_factory, ttl_hours=settings.upload_session_ttl_hours
    )
    assert stats["removed_sessions"] == 1
    assert stats["removed_chunk_dirs"] == 1
    assert not stale_dir.exists(), "超时会话的分片目录应被清理"
    assert fresh_dir.exists(), "新会话不受 GC 影响"

    async with db_factory() as db:
        left = {
            s.id
            for s in (
                await db.execute(
                    select(UploadSession).where(UploadSession.owner_id == "gc-user")
                )
            ).scalars()
        }
    assert stale.id not in left
    assert fresh.id in left

    # 清理痕迹
    import shutil

    shutil.rmtree(fresh_dir, ignore_errors=True)
    async with db_factory() as db:
        await db.execute(
            UploadSession.__table__.delete().where(UploadSession.owner_id == "gc-user")
        )
        await db.commit()


@pytest.mark.asyncio
async def test_gc_dry_run_reports_without_deleting(db_factory):
    stale = _mk_session(hours_stale=48)
    stale_dir = _chunk_dir(stale.id)
    async with db_factory() as db:
        db.add(stale)
        await db.commit()

    stats = await purge_stale_upload_sessions(
        session_factory=db_factory, ttl_hours=24, dry_run=True
    )
    assert stats["scanned"] == 1
    assert stats["removed_sessions"] == 0
    assert stale_dir.exists(), "dry-run 不得删除任何东西"

    import shutil

    shutil.rmtree(stale_dir, ignore_errors=True)
    async with db_factory() as db:
        await db.execute(UploadSession.__table__.delete().where(UploadSession.id == stale.id))
        await db.commit()


@pytest.mark.asyncio
async def test_gc_disabled_when_ttl_non_positive(db_factory):
    stale = _mk_session(hours_stale=48)
    async with db_factory() as db:
        db.add(stale)
        await db.commit()

    stats = await purge_stale_upload_sessions(session_factory=db_factory, ttl_hours=0)
    assert stats["removed_sessions"] == 0

    async with db_factory() as db:
        await db.execute(UploadSession.__table__.delete().where(UploadSession.id == stale.id))
        await db.commit()
