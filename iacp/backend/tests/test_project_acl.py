"""项目资源 ACL：授权层级、临时授权过期、转交与可见列表。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.project import Project
from app.services import project_acl


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def project(db):
    p = Project(name=f"acl-{uuid.uuid4().hex[:8]}", owner_id="owner-1")
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


def _user(uid: str, role: str = "user") -> dict:
    return {"id": uid, "role": role, "username": uid}


@pytest.mark.asyncio
async def test_owner_and_admin_always_access(db, project):
    assert await project_acl.has_access(db, project, _user("owner-1")) is True
    assert await project_acl.has_access(db, project, _user("boss", "admin")) is True
    assert await project_acl.has_access(db, project, _user("stranger")) is False


@pytest.mark.asyncio
async def test_grant_levels_and_expiry(db, project):
    await project_acl.grant(db, project.id, "user", "alice", "read")
    assert await project_acl.has_access(db, project, _user("alice"), "read") is True
    assert await project_acl.has_access(db, project, _user("alice"), "write") is False

    # write >= read
    await project_acl.grant(db, project.id, "user", "bob", "write")
    assert await project_acl.has_access(db, project, _user("bob"), "write") is True
    assert await project_acl.has_access(db, project, _user("bob"), "manage") is False

    # 角色授权
    await project_acl.grant(db, project.id, "role", "biz_admin", "manage")
    assert await project_acl.has_access(db, project, _user("x", "biz_admin"), "manage") is True

    # 过期授权失效
    expires = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    await project_acl.grant(db, project.id, "user", "carol", "write", expires_at=expires)
    assert await project_acl.has_access(db, project, _user("carol"), "read") is False

    # 未到期授权有效
    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    await project_acl.grant(db, project.id, "user", "dave", "read", expires_at=future)
    assert await project_acl.has_access(db, project, _user("dave"), "read") is True


@pytest.mark.asyncio
async def test_revoke_and_list(db, project):
    item = await project_acl.grant(db, project.id, "user", "eve", "read")
    assert len(await project_acl.list_acls(db, project.id)) >= 1
    assert await project_acl.revoke(db, project.id, item["id"]) is True
    assert await project_acl.revoke(db, project.id, item["id"]) is False
    assert await project_acl.has_access(db, project, _user("eve")) is False


@pytest.mark.asyncio
async def test_granted_project_ids(db, project):
    uid = f"u-{uuid.uuid4().hex[:8]}"
    await project_acl.grant(db, project.id, "user", uid, "read")
    ids = await project_acl.granted_project_ids(db, _user(uid))
    assert project.id in ids
    # 过期后不再返回
    expires = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    p2 = Project(name=f"acl2-{uuid.uuid4().hex[:6]}", owner_id="other")
    db.add(p2)
    await db.commit()
    await db.refresh(p2)
    await project_acl.grant(db, p2.id, "user", uid, "read", expires_at=expires)
    ids2 = await project_acl.granted_project_ids(db, _user(uid))
    assert p2.id not in ids2
