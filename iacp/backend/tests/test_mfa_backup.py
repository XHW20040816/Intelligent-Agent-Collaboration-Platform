"""备用验证器（第二台 TOTP 设备）：绑定、登录校验与解绑约束。"""
import time
import uuid

import pytest
from fastapi import HTTPException

from app.core import totp
from app.db import async_session
from app.models.user import User
from app.services import auth_service


def _code(secret: str) -> str:
    return totp._code_at(secret, int(time.time()))


@pytest.mark.asyncio
async def test_backup_authenticator_end_to_end():
    async with async_session() as db:
        user = User(
            username=f"mfa_{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="user",
            status="active",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

        primary = await auth_service.mfa_setup(db, user.id)
        await auth_service.mfa_enable(db, user.id, _code(primary["secret"]))

        backup = await auth_service.mfa_backup_setup(db, user.id)
        assert "Backup" in backup["otpauth_uri"]
        await auth_service.mfa_backup_enable(db, user.id, _code(backup["secret"]))

        await db.refresh(user)
        status = await auth_service.mfa_status(db, user.id)
        assert status["enabled"] is True
        assert status["backup_enabled"] is True
        # 还没生成恢复码：余量为 0，前端应提示自助生成
        assert status["recovery_codes_remaining"] == 0
        assert status["recovery_codes_low"] is True

        # 主验证器与备用验证器的动态码都能通过登录校验
        assert await auth_service._verify_totp_any(user, _code(primary["secret"])) is True
        assert await auth_service._verify_totp_any(user, _code(backup["secret"])) is True
        assert await auth_service._verify_totp_any(user, "000000") is False

        # 解绑必须用主验证器动态码：只拿到备用设备不能摘掉主因子
        with pytest.raises(HTTPException) as exc:
            await auth_service.mfa_backup_disable(db, user.id, _code(backup["secret"]))
        assert exc.value.status_code == 400

        await auth_service.mfa_backup_disable(db, user.id, _code(primary["secret"]))
        await db.refresh(user)
        assert user.mfa_backup_secret is None
        assert (await auth_service.mfa_status(db, user.id))["backup_enabled"] is False


@pytest.mark.asyncio
async def test_backup_setup_requires_primary_mfa():
    async with async_session() as db:
        user = User(
            username=f"mfa_{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="user",
            status="active",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        with pytest.raises(HTTPException) as exc:
            await auth_service.mfa_backup_setup(db, user.id)
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_disable_clears_backup_secret():
    async with async_session() as db:
        user = User(
            username=f"mfa_{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="user",
            status="active",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        primary = await auth_service.mfa_setup(db, user.id)
        await auth_service.mfa_enable(db, user.id, _code(primary["secret"]))
        backup = await auth_service.mfa_backup_setup(db, user.id)
        await auth_service.mfa_backup_enable(db, user.id, _code(backup["secret"]))

        await auth_service.mfa_disable(db, user.id, _code(primary["secret"]))
        await db.refresh(user)
        assert user.mfa_secret is None and user.mfa_backup_secret is None
