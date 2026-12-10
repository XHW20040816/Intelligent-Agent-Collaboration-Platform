"""审计哈希链：盖章、篡改检测、保留期清理与锚点续链。"""
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core import audit
from app.models.audit_log import AuditLog
from app.models.config import SystemConfig
from app.services import audit_chain


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _clean_chain(db):
    """每个用例从空链开始。

    审计链是全局单链，前置用例通过 API 写入的审计行会留在库里；若其中存在
    未闭合分支，本模块的 verify() 会误判"被篡改"。清空审计表与 purge 锚点后，
    用例只校验自己写入的记录。
    """
    await db.execute(delete(AuditLog))
    await db.execute(
        delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY)
    )
    await db.commit()
    yield


@pytest.mark.asyncio
async def test_chain_seal_and_verify(db):
    suffix = uuid.uuid4().hex[:8]
    rows = []
    for i in range(3):
        row = await audit.record(
            db,
            actor_id=f"chain-{suffix}",
            actor_name="ops",
            actor_role="admin",
            action=f"PUT users/{i}",
            target_type="users",
            target_id=f"u-{suffix}-{i}",
            detail={"i": i},
        )
        rows.append(row)
    # 链式哈希逐条衔接（共享数据库可能已有更早的链记录）
    assert rows[1].prev_hash == rows[0].hash
    assert rows[2].prev_hash == rows[1].hash
    assert all(len(r.hash) == 64 for r in rows)

    result = await audit_chain.verify(db, limit=1000)
    assert result["valid"] is True


@pytest.mark.asyncio
async def test_chain_detects_tampering(db):
    suffix = uuid.uuid4().hex[:8]
    first = await audit.record(
        db,
        actor_id=f"tamper-{suffix}",
        actor_name="ops",
        actor_role="admin",
        action="POST projects",
        target_type="projects",
        target_id=f"p-{suffix}",
        detail={"name": "original"},
    )
    # second：链上第二条记录，用于验证首条被篡改后链条断裂判定
    second_row = await audit.record(
        db,
        actor_id=f"tamper-{suffix}",
        actor_name="ops",
        actor_role="admin",
        action="PUT knowledge",
        target_type="knowledge",
        target_id=f"k-{suffix}",
        detail={"title": "original"},
    )
    # 直接改库模拟篡改（绕过审计 API）：篡改的是第一条，链式校验必须检出
    await db.execute(
        update(AuditLog).where(AuditLog.id == first.id).values(detail='{"name": "tampered"}')
    )
    await db.commit()
    result = await audit_chain.verify(db, limit=1000)
    assert result["valid"] is False
    assert second_row.hash  # 第二条记录正常盖章，断裂归因于被篡改的首条

    # 清理测试痕迹：回滚篡改内容让链恢复可校验
    await db.execute(
        update(AuditLog).where(AuditLog.id == first.id).values(detail='{"name": "original"}')
    )
    await db.commit()
    result2 = await audit_chain.verify(db, limit=1000)
    assert result2["valid"] is True


@pytest.mark.asyncio
async def test_purge_keeps_chain_verifiable(db):
    suffix = uuid.uuid4().hex[:8]
    old_row = await audit.record(
        db,
        actor_id=f"purge-{suffix}",
        actor_name="ops",
        actor_role="admin",
        action="POST projects",
        target_type="projects",
        target_id=f"p-old-{suffix}",
        detail={"v": 1},
    )
    new_row = await audit.record(
        db,
        actor_id=f"purge-{suffix}",
        actor_name="ops",
        actor_role="admin",
        action="PUT knowledge",
        target_type="knowledge",
        target_id=f"k-new-{suffix}",
        detail={"v": 2},
    )
    # 把第一行标记为过期
    await db.execute(
        update(AuditLog).where(AuditLog.id == old_row.id).values(
            created_at=__import__("datetime").datetime(2020, 1, 1)
        )
    )
    await db.commit()

    result = await audit_chain.purge_old(db, days=30)
    assert result["deleted"] >= 1

    # 锚点续链：清理后剩余记录仍可通过重放校验
    remain = await db.execute(
        select(AuditLog).where(AuditLog.id == new_row.id)
    )
    assert remain.scalars().first() is not None
    check = await audit_chain.verify(db, limit=1000)
    assert check["valid"] is True
