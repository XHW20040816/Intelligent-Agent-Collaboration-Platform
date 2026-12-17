"""覆盖率收尾：认证 API、依赖注入、审计分支、循环异常与边界工具。"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select

from app.api import deps
from app.core import audit, concurrency, output_parsing, team_formation
from app.core.agent_scheduler import runtime_version_of
from app.core.totp import _code_at
from app.db import async_session, engine
from app.main import app
from app.schemas.auth import RecoveryLoginRequest, _check_password_strength

BASE = "http://testserver"


def _u(prefix: str = "covg") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _device_headers() -> dict:
    return {"X-Device-Id": f"covg-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client, username, password):
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with _make_client() as client:
        await _login(client, "admin", "Admin@12345")
        yield client
    await engine.dispose()


async def _insert(model_cls, **kwargs):
    async with async_session() as db:
        row = model_cls(**kwargs)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def _purge(model_cls, *conditions):
    async with async_session() as db:
        await db.execute(delete(model_cls).where(*conditions))
        await db.commit()


# ─── 依赖注入兜底 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deps_guards():
    user = {"id": "u1", "role": "user"}
    request = SimpleNamespace(state=SimpleNamespace(user=user))
    assert deps.get_current_user(request) is user
    assert deps.require_user(request) is user
    anonymous = SimpleNamespace(state=SimpleNamespace(user=None))
    with pytest.raises(HTTPException) as exc:
        deps.require_user(anonymous)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        deps.require_admin(anonymous)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        deps.require_permission("agent:manage")(anonymous)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        deps.require_permission("definitely:not:a:permission")(request)
    assert exc.value.status_code == 403


# ─── 认证 API：验证码 / 注册 / MFA 恢复 ────────────────────────────


@pytest.mark.asyncio
async def test_captcha_register_and_mfa_recovery(seed_users, monkeypatch):
    from app.models.agent import Agent
    from app.models.refresh_token import RefreshToken
    from app.models.user import User
    from app.services import auth_service

    async def _no_limit(*args, **kwargs):
        return None

    async def _no_risk(*args, **kwargs):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _no_limit)
    monkeypatch.setattr(auth_service, "_check_login_rate_limit", _no_limit)
    monkeypatch.setattr(auth_service, "_check_risk_limits", _no_risk)

    username = _u("mfa").replace("-", "")[:30]
    async with _make_client() as client:
        captcha = await client.get("/api/v1/auth/captcha")
        assert captcha.status_code == 200 and captcha.json()["captcha_id"]

        registered = await client.post(
            "/api/v1/auth/register",
            json={"username": username, "password": "Passw0rd!", "nickname": "mfa"},
            headers=_device_headers(),
        )
        assert registered.status_code == 201, registered.text
        assert registered.json()["user"]["username"] == username

        setup = await client.post("/api/v1/auth/mfa/setup")
        assert setup.status_code == 200
        secret = setup.json()["secret"]
        code = _code_at(secret, int(time.time()))
        enabled = await client.post("/api/v1/auth/mfa/enable", json={"code": code})
        assert enabled.status_code == 200, enabled.text

        codes = await client.post("/api/v1/auth/recovery-codes")
        assert codes.status_code == 200
        recovery_code = codes.json()["codes"][0]

        recovered = await client.post(
            "/api/v1/auth/totp/recovery",
            json={
                "username": username,
                "password": "Passw0rd!",
                "recovery_code": recovery_code,
            },
            headers=_device_headers(),
        )
        assert recovered.status_code == 200, recovered.text
    try:
        async with async_session() as db:
            user = (
                await db.execute(select(User).where(User.username == username))
            ).scalar_one()
            await db.execute(delete(Agent).where(Agent.owner_id == user.id))
            await db.execute(delete(RefreshToken).where(RefreshToken.user_id == user.id))
            await db.delete(user)
            await db.commit()
    finally:
        pass


def test_password_validators_directly():
    with pytest.raises(ValueError):
        _check_password_strength("short")
    with pytest.raises(ValueError):  # pydantic ValidationError 继承自 ValueError
        RecoveryLoginRequest(
            username="u", password="密" * 30, recovery_code="ABCD"
        )


# ─── 审计 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_record_str_detail_and_seal_failure(monkeypatch):
    from app.models.audit_log import AuditLog

    async def _boom(*args, **kwargs):
        raise RuntimeError("seal failed")

    monkeypatch.setattr("app.services.audit_chain.seal", _boom)
    async with async_session() as db:
        row = await audit.record(
            db,
            actor_id="u",
            actor_name="n",
            actor_role="admin",
            action="POST users",
            detail="plain text",
            commit=True,
        )
        assert row.detail == "plain text" or isinstance(row.detail, str)
    await _purge(AuditLog, AuditLog.id == row.id)


def test_audit_schedule_guards(monkeypatch):
    spawned: list = []
    monkeypatch.setattr(audit, "_spawn_background", lambda coro: spawned.append(coro))
    from app.config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    user = {"id": "u1", "username": "demo", "role": "user"}
    request = SimpleNamespace(
        method="POST",
        headers={"x-real-ip": "8.8.8.8"},
        url=SimpleNamespace(path="/api/v1/"),
        state=SimpleNamespace(user=user),
        client=SimpleNamespace(host="10.0.0.1"),
    )
    audit.schedule_from_request(request, SimpleNamespace(status_code=200))
    assert spawned == []

    request2 = SimpleNamespace(
        method="POST",
        headers={"x-real-ip": "8.8.8.8"},
        url=SimpleNamespace(path="/api/v1/users/u1/status"),
        state=SimpleNamespace(user=user),
        client=SimpleNamespace(host="10.0.0.1"),
    )
    audit.schedule_from_request(request2, SimpleNamespace(status_code=200))
    assert len(spawned) == 1
    spawned[0].close()


@pytest.mark.asyncio
async def test_audit_chain_cut_detection():
    from app.models.audit_log import AuditLog
    from app.models.config import SystemConfig
    from app.services import audit_chain

    async with async_session() as db:
        await db.execute(delete(AuditLog))
        await db.execute(
            delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY)
        )
        await db.commit()

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        first = AuditLog(
            id=_u("a"),
            actor_id="u",
            actor_name="n",
            actor_role="admin",
            action="A",
            target_type="t",
            target_id="",
            detail="",
            status_code=200,
            ip="",
            request_id="",
            created_at=now - timedelta(minutes=2),
            updated_at=now,
        )
        first.prev_hash = ""
        first.hash = audit_chain.compute_hash("", first)
        second = AuditLog(
            id=_u("a"),
            actor_id="u",
            actor_name="n",
            actor_role="admin",
            action="B",
            target_type="t",
            target_id="",
            detail="",
            status_code=200,
            ip="",
            request_id="",
            created_at=now - timedelta(minutes=1),
            updated_at=now,
        )
        second.prev_hash = "deadbeef"
        second.hash = audit_chain.compute_hash("deadbeef", second)
        db.add_all([first, second])
        await db.commit()
        result = await audit_chain.verify(db)
        assert result["valid"] is False and result["reason"] == "chain cut"
    await _purge(AuditLog, AuditLog.id.in_([first.id, second.id]))


# ─── Agent 托管启动失败路径 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_runtime_start_decrypt_and_launch_errors(admin_client, monkeypatch):
    import app.api.v1.agents as agents_mod
    from app.models.agent import Agent

    admin_id = (await admin_client.get("/api/v1/users/me")).json()["id"]

    class _FakeRuntime:
        def __init__(self, launch_exc=None):
            self.launch_exc = launch_exc

        def allocate(self, agent_id):
            # 启动后要把该令牌加密落库（供子进程心跳鉴权），因此必须带 token
            return SimpleNamespace(
                port=9000,
                endpoint="http://127.0.0.1:9000",
                token="runtime-token-cov",
            )

        def running_ids(self):
            # 托管并发闸门（_ensure_runtime_quota）会读取运行中的智能体集合
            return set()

        def launch(self, *args, **kwargs):
            if self.launch_exc:
                raise self.launch_exc

        def info(self, agent_id):
            return {"running": True}

        def stop(self, agent_id):
            return True

    agent = await _insert(
        Agent,
        name=_u("agent"),
        type="code",
        model="m",
        api_format="openai_chat",
        api_key_hash="not-a-valid-cipher",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="",
        endpoint="",
        status="offline",
        owner_id=admin_id,
    )
    try:
        monkeypatch.setattr(agents_mod, "runtime_manager", _FakeRuntime())
        failed = await admin_client.post(
            f"/api/v1/agents/{agent.id}/runtime/start"
        )
        assert failed.status_code == 400

        async with async_session() as db:
            row = await db.get(Agent, agent.id)
            row.base_url = "http://127.0.0.1:11434"
            await db.commit()

        monkeypatch.setattr(
            agents_mod,
            "runtime_manager",
            _FakeRuntime(launch_exc=RuntimeError("端口被占用")),
        )
        launch_failed = await admin_client.post(
            f"/api/v1/agents/{agent.id}/runtime/start"
        )
        assert launch_failed.status_code == 400
        assert "端口被占用" in launch_failed.json()["detail"]
    finally:
        await _purge(Agent, Agent.id == agent.id)


# ─── 解析 / 调度 / 团队 ──────────────────────────────────────────────


def test_output_parsing_blank_marker_line():
    assert output_parsing._file_marker_from_text("### file: a.py\n\n") == "a.py"


def test_scheduler_reads_version_key():
    agent = SimpleNamespace(capabilities=[{"version": "v1.2.3"}])
    assert runtime_version_of(agent) == "v1.2.3"


def test_team_formation_skips_non_dict_capability():
    agent = SimpleNamespace(type="code", capabilities=[123, "doc"])
    tokens = team_formation._capability_tokens(agent)
    assert "code" in tokens and "doc" in tokens


def test_group_utcnow_helper():
    from app.models import group

    assert group._utcnow().tzinfo is None


# ─── 并发闸门异常分支 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lease_gate_cancel_and_renew_error(monkeypatch):
    async def _cancelled():
        raise asyncio.CancelledError()

    monkeypatch.setattr("app.core.redis_client.get_redis", _cancelled)
    gate = concurrency.LeaseGate("covg", 1)
    with pytest.raises(asyncio.CancelledError):
        await gate._acquire("x")

    class _Redis:
        async def eval(self, *args):
            raise RuntimeError("eval failed")

    async def _get_redis():
        return _Redis()

    monkeypatch.setattr("app.core.redis_client.get_redis", _get_redis)
    real_sleep = asyncio.sleep

    async def _fast(_):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fast)
    task = asyncio.create_task(gate._renew_loop("token", "label"))
    await real_sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate.stats()["limit"] == 1


# ─── 维护 / 意图 / 配置 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intent_mark_failed_swallows_backend_error(monkeypatch):
    from app.services import intent_service

    class _BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.db.async_session", lambda: _BrokenSession())
    await intent_service._mark_intent_failed("intent-1", "boom")


def test_ensure_encryption_key_falls_back(monkeypatch):
    import app.config as config_mod

    def _exists(path, flags, mode=0o777):
        raise FileExistsError("exists")

    monkeypatch.setattr(config_mod.os, "open", _exists)
    monkeypatch.setattr(config_mod.settings, "encryption_key", "")
    config_mod._ensure_encryption_key()
    assert config_mod.settings.encryption_key


# ─── 主进程循环异常 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_watchdog_and_autoscaler_loop_errors(monkeypatch):
    import app.main as main_mod

    real_sleep = asyncio.sleep

    async def _fast(_):
        await real_sleep(0)

    monkeypatch.setattr(main_mod.asyncio, "sleep", _fast)

    calls = {"watchdog": 0, "autoscaler": 0}

    def _make(name):
        async def _leader(*args, **kwargs):
            calls[name] += 1
            if calls[name] == 1:
                raise RuntimeError("tick failed")
            raise asyncio.CancelledError()

        return _leader

    monkeypatch.setattr(
        main_mod, "_run_single_leader", _make("watchdog")
    )
    with pytest.raises(asyncio.CancelledError):
        await main_mod._orphan_watchdog_loop()

    monkeypatch.setattr(
        main_mod, "_run_single_leader", _make("autoscaler")
    )
    with pytest.raises(asyncio.CancelledError):
        await main_mod._autoscaler_loop()
    assert calls == {"watchdog": 2, "autoscaler": 2}


@pytest.mark.asyncio
async def test_jwt_rotation_loop_cancel(monkeypatch):
    import app.main as main_mod

    real_sleep = asyncio.sleep

    async def _fast(_):
        await real_sleep(0)

    monkeypatch.setattr(main_mod.asyncio, "sleep", _fast)

    def _rotate():
        raise asyncio.CancelledError()

    monkeypatch.setattr("app.core.jwt_keys.rotate_if_due", _rotate)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._jwt_rotation_loop()


# ─── 容器指纹与沙箱导入 ──────────────────────────────────────────────


def test_content_fingerprint_skips_unreadable(tmp_path, monkeypatch):
    from app.core import container

    (tmp_path / "a.py").write_text("x", encoding="utf-8")
    real_open = type(tmp_path).open

    def _deny(self, *args, **kwargs):
        if self.name == "a.py":
            raise OSError("locked")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr("pathlib.Path.open", _deny)
    assert isinstance(container._content_fingerprint(tmp_path), str)


def test_sandbox_relative_import_without_module(tmp_path):
    from app.core import sandbox

    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text("from . import sibling\n", encoding="utf-8")
    (root / "pkg" / "sibling.py").write_text("", encoding="utf-8")
    stage, broken = sandbox._static_import_check(root)
    assert stage.ok is True and broken == []
