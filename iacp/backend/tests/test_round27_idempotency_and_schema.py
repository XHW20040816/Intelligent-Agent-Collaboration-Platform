"""第 27 轮：重复提交烧钱 + 启动自检对新增列失效。

1. `POST /intents` 同步调 LLM（120s × 2），前端 180s 超时。用户刷新再点，
   过去会再建一个 Intent + Project，再调一次 LLM。现在客户端带 Idempotency-Key，
   服务端落到 intents.request_key，以 (owner_id, request_key) 唯一索引保证
   同一次提交只解析一次。存在数据库而非 Redis：单 worker 重启后依然有效。
2. `main.py` 的 EXPECTED_MIGRATION 停留在上一版，且 REQUIRED_COLUMNS 只检查
   projects.owner_id —— 库停在旧迁移时启动"通过"，随后项目接口全 500。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.base import Base
from app.models.intent import Intent


@pytest_asyncio.fixture
async def intent_db(tmp_path):
    # NullPool 下 :memory: 每次都是新连接、新空库，必须用文件库才能跨 session 查询
    db_path = tmp_path / "idempotency.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool, future=True
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    yield session_maker
    await engine.dispose()


def test_expected_migration_matches_alembic_head():
    """启动自检动态解析 alembic head：解析结果必须与手工解析的迁移链 head 一致。

    旧实现是手写 EXPECTED_MIGRATION 常量，新增迁移忘了同步就假告警；
    现改为 _alembic_head() 运行时解析，这里用独立正则解析做交叉验证，
    同时守护"迁移链单 head"这一约束。
    """
    from app.main import _alembic_head

    versions = Path(__file__).resolve().parent.parent / "migrations" / "versions"
    revisions: dict[str, str | None] = {}
    for path in versions.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        # 兼容 revision = "x" 与 revision: str = "x" 两种写法
        rev = re.search(r"^revision\s*(?::[^=]+)?=\s*[\"']([^\"']+)", text, re.MULTILINE)
        if not rev:
            continue
        down = re.search(
            r"^down_revision\s*(?::[^=]+)?=\s*[\"']([^\"']+)", text, re.MULTILINE
        )
        revisions[rev.group(1)] = down.group(1) if down else None

    assert revisions, "没有找到迁移文件"
    parents = {down for down in revisions.values() if down}
    heads = [rev for rev in revisions if rev not in parents]
    assert len(heads) == 1, f"迁移链存在多个 head: {heads}"
    assert _alembic_head() == heads[0]


def test_required_columns_cover_project_state():
    """项目状态机的新列必须进启动自检，否则旧库会带病启动。"""
    from app.main import REQUIRED_COLUMNS

    required = REQUIRED_COLUMNS.get("projects", set())
    assert {"owner_id", "status", "status_detail", "verify"} <= required


@pytest.mark.asyncio
async def test_request_key_is_persisted(intent_db):
    """幂等键必须真正落库，进程重启后仍可查到。"""
    import app.services.intent_service as service
    from app.services.intent_service import create_intent

    async def fake_parse(*args, **kwargs):
        return {"intent_type": "build", "subtasks": []}

    original = service.parse_intent
    service.parse_intent = fake_parse
    try:
        async with intent_db() as db:
            intent = await create_intent(
                db, "做一个学生管理系统", owner_id="u1", request_key="idem-1"
            )
            assert intent.request_key == "idem-1"
    finally:
        service.parse_intent = original

    async with intent_db() as db:
        row = (
            await db.execute(select(Intent).where(Intent.request_key == "idem-1"))
        ).scalar_one_or_none()
        assert row is not None
        assert row.owner_id == "u1"


@pytest.mark.asyncio
async def test_same_request_key_cannot_be_inserted_twice(intent_db):
    """唯一索引是并发幂等的最后防线：同 key 只能有一条意图。"""
    async with intent_db() as db:
        db.add(
            Intent(
                user_input="x", owner_id="u1", request_key="dup-key", status="parsed"
            )
        )
        await db.commit()

    async with intent_db() as db:
        db.add(
            Intent(
                user_input="x", owner_id="u1", request_key="dup-key", status="parsed"
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_request_key_is_scoped_by_owner(intent_db):
    """不同用户可以使用相同的 key，互不干扰。"""
    async with intent_db() as db:
        db.add(Intent(user_input="x", owner_id="u1", request_key="k"))
        db.add(Intent(user_input="y", owner_id="u2", request_key="k"))
        await db.commit()

    async with intent_db() as db:
        rows = (await db.execute(select(Intent).where(Intent.request_key == "k"))).scalars().all()
        assert len(rows) == 2


@pytest.mark.asyncio
async def test_null_request_key_allows_legacy_submissions(intent_db):
    """旧客户端/未带键的提交不受唯一索引影响。"""
    async with intent_db() as db:
        db.add(Intent(user_input="a", owner_id="u1", request_key=None))
        db.add(Intent(user_input="b", owner_id="u1", request_key=None))
        await db.commit()

    async with intent_db() as db:
        rows = (await db.execute(select(Intent))).scalars().all()
        assert len(rows) == 2
