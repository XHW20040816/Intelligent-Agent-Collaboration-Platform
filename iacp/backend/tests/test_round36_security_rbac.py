"""第 36 轮：验证码、IP/设备风控、JWT 密钥轮换、角色权限矩阵。"""
import json

import jwt
import pytest
from fastapi import HTTPException

from app.config import settings
from app.core import captcha, jwt_keys
from app.services import auth_service


def test_jwt_auto_rotation(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(settings, "jwt_key_ring", "")
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "keys.json"))
    monkeypatch.setattr(settings, "jwt_key_rotate_days", 30)
    jwt_keys.reset_cache()
    old = datetime.now(timezone.utc) - timedelta(days=40)
    jwt_keys.write_key_ring([{
        "kid": "old", "secret": "s" * 32, "active": True, "created_at": old.isoformat(),
    }])
    changed = jwt_keys.rotate_if_due()
    assert changed and changed["old_kid"] == "old"
    ring = jwt_keys.key_ring()
    assert len(ring) == 2 and ring[-1]["active"] is True
    assert jwt_keys.rotate_if_due() is None


def test_virus_scan_skipped_without_host(monkeypatch):
    from app.core.virus_scan import _scan_sync

    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    assert _scan_sync(b"hello") == "skipped"


def test_totp_roundtrip(monkeypatch):
    from app.core import totp

    secret = totp.generate_secret()
    code = totp._code_at(secret, int(__import__("time").time()))
    assert totp.verify_code(secret, code)
    assert not totp.verify_code(secret, "000000")
    assert totp.provisioning_uri(secret, "alice").startswith("otpauth://totp/")


def test_captcha_one_shot(monkeypatch):
    import asyncio

    monkeypatch.setattr(captcha, "_generate_code", lambda length=4: "A7K2")

    async def _run():
        item = await captcha.create_captcha()
        assert item["image"].startswith("data:image/png;base64,")
        assert await captcha.verify_captcha(item["captcha_id"], "wrong") is False

        item2 = await captcha.create_captcha()
        assert await captcha.verify_captcha(item2["captcha_id"], "a7k2") is True
        assert await captcha.verify_captcha(item2["captcha_id"], "a7k2") is False

    asyncio.run(_run())


def test_jwt_rotation_keeps_old_token_valid(monkeypatch):
    secret_old = "old-secret-" + "x" * 24
    secret_new = "new-secret-" + "y" * 24
    monkeypatch.setattr(settings, "jwt_key_ring", json.dumps([
        {"kid": "k-old", "secret": secret_old, "active": False},
        {"kid": "k-new", "secret": secret_new, "active": True},
    ]))
    jwt_keys.reset_cache()

    old_token = jwt.encode(
        {"sub": "u1", "type": "access"},
        secret_old,
        algorithm=settings.jwt_algorithm,
        headers={"kid": "k-old"},
    )
    assert jwt_keys.decode(old_token)["sub"] == "u1"

    new_token = jwt_keys.encode({"sub": "u1", "type": "access"})
    assert jwt.get_unverified_header(new_token)["kid"] == "k-new"
    assert jwt_keys.decode(new_token)["sub"] == "u1"

    # 旧 key 从环里移除后，旧 token 必须失效
    monkeypatch.setattr(settings, "jwt_key_ring", json.dumps([
        {"kid": "k-new", "secret": secret_new, "active": True},
    ]))
    jwt_keys.reset_cache()
    with pytest.raises(jwt.InvalidTokenError):
        jwt_keys.decode(old_token)


def test_jwt_key_file_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "jwt_key_ring", "")
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "keys.json"))
    jwt_keys.reset_cache()
    entries = [
        {"kid": "k1", "secret": "s" * 32, "active": False},
        {"kid": "k2", "secret": "t" * 32, "active": True},
    ]
    path = jwt_keys.write_key_ring(entries)
    assert path.endswith("keys.json")
    ring = jwt_keys.key_ring()
    assert [k["kid"] for k in ring] == ["k1", "k2"]
    assert jwt_keys.signing_key()[0] == "k2"


def test_custom_role_runtime_permissions():
    from app.core import permissions

    permissions.upsert_custom_role("auditor", ["audit:read"], "审计员")
    try:
        assert permissions.has_permission("auditor", "audit:read")
        assert not permissions.has_permission("auditor", "user:manage")
        assert "auditor" in permissions.assignable_roles()
    finally:
        permissions.remove_custom_role("auditor")


def test_permissions_matrix():
    from app.core.permissions import (
        has_permission,
        permissions_for_role,
        required_permission,
    )

    assert has_permission("admin", "anything")
    assert has_permission("ops_admin", "agent:manage")
    assert not has_permission("ops_admin", "user:manage")
    assert has_permission("biz_admin", "user:manage")
    assert not has_permission("biz_admin", "config:manage")
    assert "agent:manage" in permissions_for_role("ops_admin")

    assert required_permission("/api/v1/users", "GET") == "user:manage"
    assert required_permission("/api/v1/users/me", "PUT") is None
    assert required_permission("/api/v1/config", "POST") == "config:manage"
    assert required_permission("/api/v1/knowledge/organize", "POST") is None
    assert required_permission("/api/v1/audit-logs", "GET") == "audit:read"
    assert required_permission("/api/v1/audit-logs/purge", "POST") == "audit:purge"


def test_dynamic_rule_cannot_shadow_builtin_permissions():
    from app.services.permission_registry import _assert_rule_allowed

    # 这些前缀会以 startswith 命中 /api/v1/agents 等内置保护路径
    for prefix in ("/api/v1/agent", "/api/v1/a", "/api/v1/"):
        with pytest.raises(ValueError):
            _assert_rule_allowed(prefix, True)
    _assert_rule_allowed("/api/v1/reports", True)


@pytest.mark.asyncio
async def test_login_requires_captcha_after_failures(monkeypatch):
    async def _count(key, window):
        return 3

    monkeypatch.setattr(auth_service, "_failure_count", _count)
    # 前两步放行
    async def _ok(*a, **k):
        return None
    monkeypatch.setattr(auth_service, "_check_login_rate_limit", _ok)
    monkeypatch.setattr(auth_service, "_check_risk_limits", _ok)

    with pytest.raises(HTTPException) as exc:
        await auth_service.login(None, "alice", "pw")
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "captcha_required"


@pytest.mark.asyncio
async def test_login_risk_limits_block_by_ip(monkeypatch):
    async def _count(key, window):
        return 100 if key.startswith("login_ip:") else 0

    monkeypatch.setattr(auth_service, "_failure_count", _count)
    with pytest.raises(HTTPException) as exc:
        await auth_service._check_risk_limits("1.2.3.4", "dev")
    assert exc.value.status_code == 429
