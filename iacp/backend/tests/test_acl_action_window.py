"""项目 ACL 的细粒度授权：操作白名单与生效窗口。

覆盖"只给 file:write 不给删项目"、"授权下周才生效"、"白名单为空=全量"
以及录入阶段的参数校验（未知操作名、窗口顺序颠倒）。
"""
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
    p = Project(name=f"acl-x-{uuid.uuid4().hex[:8]}", owner_id="owner-x")
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


def _user(uid: str, role: str = "user") -> dict:
    return {"id": uid, "role": role, "username": uid}


@pytest.mark.asyncio
async def test_action_whitelist_narrows_level(db, project):
    """write 授权只带 file:write 时：能改文件，不能读文件/删项目。"""
    await project_acl.grant(
        db, project.id, "user", "frank", "write", actions=["file:write"]
    )

    assert await project_acl.has_access(db, project, _user("frank"), "write", "file:write") is True
    # 层级够但操作不在白名单
    assert await project_acl.has_access(db, project, _user("frank"), "read", "file:read") is False
    assert (
        await project_acl.has_access(db, project, _user("frank"), "manage", "project:delete")
        is False
    )
    # 未指明操作时不放行（fail-closed）
    assert await project_acl.has_access(db, project, _user("frank"), "read") is False


@pytest.mark.asyncio
async def test_empty_actions_means_full_level(db, project):
    """白名单为空保持旧语义：该层级下全部操作可用。"""
    await project_acl.grant(db, project.id, "user", "gina", "manage")
    for action in ("file:read", "file:write", "project:delete", ""):
        assert await project_acl.has_access(db, project, _user("gina"), "manage", action) is True


@pytest.mark.asyncio
async def test_namespace_wildcard(db, project):
    await project_acl.grant(
        db, project.id, "user", "henry", "write", actions=["file:*"]
    )
    assert await project_acl.has_access(db, project, _user("henry"), "write", "file:write") is True
    assert await project_acl.has_access(db, project, _user("henry"), "read", "file:read") is True
    assert await project_acl.has_access(db, project, _user("henry"), "write", "verify:run") is False


@pytest.mark.asyncio
async def test_activation_window(db, project):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # 未来才生效
    await project_acl.grant(
        db,
        project.id,
        "user",
        "ivy",
        "read",
        not_before=now + timedelta(hours=2),
        expires_at=now + timedelta(days=1),
    )
    assert await project_acl.has_access(db, project, _user("ivy"), "read") is False
    assert project.id not in await project_acl.granted_project_ids(db, _user("ivy"))

    # 窗口内
    await project_acl.grant(
        db,
        project.id,
        "user",
        "jack",
        "read",
        not_before=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
    )
    assert await project_acl.has_access(db, project, _user("jack"), "read") is True

    items = await project_acl.list_acls(db, project.id)
    by_id = {i["grantee_id"]: i for i in items}
    assert by_id["ivy"]["active"] is False
    assert by_id["jack"]["active"] is True


@pytest.mark.asyncio
async def test_grant_validation(db, project):
    with pytest.raises(ValueError):
        await project_acl.grant(
            db, project.id, "user", "kate", "write", actions=["totally:unknown"]
        )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with pytest.raises(ValueError):
        await project_acl.grant(
            db,
            project.id,
            "user",
            "kate",
            "read",
            not_before=now + timedelta(days=2),
            expires_at=now + timedelta(days=1),
        )
    with pytest.raises(ValueError):
        await project_acl.grant(db, project.id, "user", "kate", "owner")
