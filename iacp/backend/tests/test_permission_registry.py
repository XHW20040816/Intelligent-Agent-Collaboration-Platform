"""权限点注册表：seed、增删改、动态路径规则匹配与缓存失效。"""
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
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


@pytest.mark.asyncio
async def test_seed_builtin_points_idempotent(db):
    await permission_registry.seed_builtin_points(db)
    await permission_registry.seed_builtin_points(db)
    items = await permission_registry.list_points(db)
    keys = [i["key"] for i in items]
    assert "user:manage" in keys
    # 幂等：无重复
    assert len(keys) == len(set(keys))


@pytest.mark.asyncio
async def test_point_upsert_and_delete(db):
    key = f"report:{uuid.uuid4().hex[:8]}"
    item = await permission_registry.upsert_point(db, key, "报表读取", "reports")
    assert item["key"] == key
    items = await permission_registry.list_points(db)
    assert any(i["key"] == key for i in items)
    # 更新 label
    await permission_registry.upsert_point(db, key, "报表读取v2")
    items = await permission_registry.list_points(db)
    assert any(i["key"] == key and i["label"] == "报表读取v2" for i in items)
    assert await permission_registry.delete_point(db, key) is True
    assert await permission_registry.delete_point(db, key) is False


@pytest.mark.asyncio
async def test_path_rule_dynamic_matching(db):
    rule = await permission_registry.upsert_path_rule(
        db, "", f"/api/v1/reports-{uuid.uuid4().hex[:6]}", "GET", "report:read"
    )
    await permission_registry.ensure_loaded(db)
    hit, perm = permission_registry.dynamic_required_permission(
        rule["prefix"] + "/123", "GET"
    )
    assert hit and perm == "report:read"
    # 方法范围不匹配 → 未命中
    hit2, _ = permission_registry.dynamic_required_permission(rule["prefix"], "POST")
    assert hit2 is False
    # 登录即可：permission 为空时命中但返回 None
    rule2 = await permission_registry.upsert_path_rule(
        db, "", f"/api/v1/open-{uuid.uuid4().hex[:6]}", "ALL", ""
    )
    await permission_registry.ensure_loaded(db)
    hit3, perm3 = permission_registry.dynamic_required_permission(rule2["prefix"], "POST")
    assert hit3 and perm3 is None
    await permission_registry.delete_path_rule(db, rule["id"])
    await permission_registry.delete_path_rule(db, rule2["id"])


@pytest.mark.asyncio
async def test_longest_prefix_wins(db):
    base = f"/api/v1/pfx-{uuid.uuid4().hex[:6]}"
    await permission_registry.upsert_path_rule(db, "", base, "GET", "a:read")
    await permission_registry.upsert_path_rule(db, "", base + "/admin", "GET", "b:manage")
    await permission_registry.ensure_loaded(db)
    _, perm = permission_registry.dynamic_required_permission(base + "/admin/x", "GET")
    assert perm == "b:manage"
    _, perm2 = permission_registry.dynamic_required_permission(base + "/other", "GET")
    assert perm2 == "a:read"


@pytest.mark.asyncio
async def test_invalid_rule_scope_rejected(db):
    with pytest.raises(ValueError):
        await permission_registry.upsert_path_rule(db, "", "/x", "PATCH", "")
