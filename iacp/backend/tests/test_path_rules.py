"""路径规则回退语义：数据库未命中时回退内置常量规则。"""
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.permissions import required_permission
from app.services import permission_registry


@pytest_asyncio.fixture(autouse=True)
async def _clean_cache():
    await permission_registry.invalidate()
    yield
    await permission_registry.invalidate()


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


def test_builtin_rules_without_db_cache():
    # 缓存未加载时（_rules_cache=None）应完整回退内置规则
    assert required_permission("/api/v1/users", "GET") == "user:manage"
    assert required_permission("/api/v1/config", "POST") == "config:manage"
    assert required_permission("/api/v1/agents", "POST") == "agent:manage"
    assert required_permission("/api/v1/users/me", "PUT") is None


@pytest.mark.asyncio
async def test_db_rule_overrides_builtin(db):
    prefix = f"/api/v1/users-{uuid.uuid4().hex[:6]}"
    await permission_registry.upsert_path_rule(db, "", prefix, "GET", "custom:read")
    await permission_registry.ensure_loaded(db)
    assert required_permission(prefix + "/1", "GET") == "custom:read"
    # 未命中数据库前缀的路径仍走内置规则
    assert required_permission("/api/v1/users", "GET") == "user:manage"
    await permission_registry.delete_path_rule(
        db, await _rule_id_by_prefix(db, prefix)
    )


async def _rule_id_by_prefix(db, prefix):
    from sqlalchemy import select

    from app.models.permission import PathRule

    row = (
        await db.execute(select(PathRule).where(PathRule.prefix == prefix))
    ).scalars().first()
    return row.id
