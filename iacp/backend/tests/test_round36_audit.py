"""结构化审计日志写入与查询、角色变更服务。"""
import uuid

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core import audit
from app.models.user import User
from app.services import user_service


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


def test_audit_field_diff_and_redaction():
    changes = audit.build_changes(
        {"role": "user", "status": "active", "api_key": "old"},
        {"role": "biz_admin", "status": "active", "api_key": "new"},
        fields=["role", "status", "api_key"],
        redact={"api_key"},
    )
    assert changes["role"] == {"before": "user", "after": "biz_admin"}
    assert "status" not in changes
    assert changes["api_key"]["redacted"] is True


@pytest.mark.asyncio
async def test_audit_record_and_list(db):
    suffix = uuid.uuid4().hex[:8]
    row = await audit.record(
        db,
        actor_id=f"actor-{suffix}",
        actor_name="ops",
        actor_role="ops_admin",
        action="PUT users",
        target_type="users",
        target_id=f"u-{suffix}",
        detail={"status": "disabled"},
        status_code=200,
        ip="127.0.0.1",
    )
    assert row.id
    listed = await audit.list_logs(db, actor_id=f"actor-{suffix}")
    assert listed["total"] == 1
    assert listed["items"][0]["target_id"] == f"u-{suffix}"
    assert '"status"' in listed["items"][0]["detail"]


@pytest.mark.asyncio
async def test_update_role_revokes_and_rejects_admin(db):
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f"r36-{suffix}", nickname="n", password_hash="x",
        role="user", status="active",
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    result = await user_service.update_user_role(db, user.id, "biz_admin")
    assert result["role"] == "biz_admin"

    user.role = "admin"
    await db.commit()
    with pytest.raises(HTTPException):
        await user_service.update_user_role(db, user.id, "user")
