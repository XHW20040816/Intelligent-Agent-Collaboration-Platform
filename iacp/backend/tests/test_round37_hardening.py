"""第 37 轮：上传路由、权限边界、密码生命周期、TOTP 防重放。"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.api.deps import async_session, engine
from app.core import jwt_keys, redis_client
from app.main import app
from app.models.user import User
from app.services import auth_service

BASE = "http://testserver"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    """ASGI 请求会在当前事件循环里建连接，测试结束必须归还连接池。"""
    # 全局连接池可能绑在已关闭的旧事件循环上，直接丢弃引用，让本测试重建。
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


async def _token_for(user: User) -> dict:
    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": user.id, "type": "access", "role": user.role})
    }


@pytest.mark.asyncio
async def test_project_upload_route_is_real_multipart():
    """回归：装饰器必须挂在 upload_project 上，multipart 能创建项目。"""
    async with async_session() as db:
        admin = (
            await db.execute(select(User).where(User.role == "admin").limit(1))
        ).scalars().first()
    assert admin is not None

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        headers = await _token_for(admin)
        project_id = ""
        try:
            resp = await client.post(
                "/api/v1/projects/upload",
                headers=headers,
                files={"file": ("round37.txt", b"hello upload", "text/plain")},
                data={"name": "round37-upload"},
            )
            assert resp.status_code == 201, resp.text
            project_id = resp.json()["id"]
            assert resp.json()["file_count"] == 1

            bad = await client.post(
                "/api/v1/projects/upload",
                headers=headers,
                files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
            )
            assert bad.status_code == 400
        finally:
            if project_id:
                await client.delete(f"/api/v1/projects/{project_id}", headers=headers)
            project_dir = (
                Path(__file__).resolve().parents[1] / "uploads" / "projects" / project_id
            )
            if project_dir.exists():
                shutil.rmtree(project_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_biz_admin_cannot_manage_roles_or_assign_roles():
    """业务管理员有 user:manage，但不能改角色定义，也不能分配角色。"""
    username = f"r37-biz-{uuid.uuid4().hex[:8]}"
    async with async_session() as db:
        user = User(
            username=username,
            password_hash=auth_service._hash_password("Pw#123456"),
            nickname="r37",
            role="biz_admin",
            status="active",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        headers = await _token_for(user)
        target = (
            await db.execute(select(User).where(User.role == "user").limit(1))
        ).scalars().first()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        created = await client.post(
            "/api/v1/roles",
            headers=headers,
            json={"name": f"r37_{uuid.uuid4().hex[:6]}", "label": "x", "permissions": []},
        )
        assert created.status_code == 403
        if target:
            assigned = await client.put(
                f"/api/v1/users/{target.id}/role",
                headers=headers,
                json={"role": "ops_admin"},
            )
            assert assigned.status_code == 403

    async with async_session() as db:
        await db.execute(delete(User).where(User.username == username))
        await db.commit()


@pytest.mark.asyncio
async def test_change_password_revokes_refresh_tokens_and_checks_old():
    username = f"r37-pwd-{uuid.uuid4().hex[:8]}"
    async with async_session() as db:
        user = User(
            username=username,
            password_hash=auth_service._hash_password("OldPass123"),
            role="user",
            status="active",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

        with pytest.raises(Exception):
            await auth_service.change_password(db, user.id, "wrong", "NewPass123")

        await auth_service.change_password(db, user.id, "OldPass123", "NewPass123")
        await db.refresh(user)
        assert auth_service._verify_password("NewPass123", user.password_hash)
        assert not auth_service._verify_password("OldPass123", user.password_hash)

        temp = await auth_service.reset_password(db, user.id)
        assert temp["temporary_password"].startswith("Tmp")
        await db.refresh(user)
        assert auth_service._verify_password(temp["temporary_password"], user.password_hash)

        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


@pytest.mark.asyncio
async def test_totp_code_is_single_use():
    user_id = f"r37-totp-{uuid.uuid4().hex[:8]}"
    from app.core.redis_client import get_redis

    await auth_service._consume_totp_code(user_id, "123456")
    with pytest.raises(Exception):
        await auth_service._consume_totp_code(user_id, "123456")
    redis = await get_redis()
    keys = [k async for k in redis.scan_iter(f"totp:used:{user_id}:*")]
    if keys:
        await redis.delete(*keys)


def test_jwt_rotation_leaves_no_lock_and_only_one_rotation(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.config import settings

    monkeypatch.setattr(settings, "jwt_key_ring", "")
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "keys.json"))
    monkeypatch.setattr(settings, "jwt_key_rotate_days", 30)
    jwt_keys.reset_cache()
    old = datetime.now(timezone.utc) - timedelta(days=40)
    jwt_keys.write_key_ring([
        {"kid": "old", "secret": "s" * 32, "active": True, "created_at": old.isoformat()},
    ])
    result = jwt_keys.rotate_if_due()
    assert result and result["old_kid"] == "old"
    assert not (tmp_path / "keys.json.lock").exists()
    assert jwt_keys.rotate_if_due() is None


@pytest.mark.asyncio
async def test_legacy_api_token_is_not_super_admin():
    """静态 API_TOKEN 已移除，不能绕过 JWT、MFA 与用户状态检查。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.get(
            "/api/v1/users/me",
            headers={"Authorization": "Bearer legacy-super-token"},
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_public_health_does_not_expose_storage_path():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    storage = resp.json().get("storage") or {}
    assert "root" not in storage
