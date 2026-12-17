"""服务层边界分支覆盖：ACL、审计链、意图、设备信誉、存储与维护。"""
from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session
from app.services import (
    agent_service,
    audit_chain,
    auth_service,
    autoscaler,
    device_risk,
    email_notifier,
    intent_service,
    maintenance,
    permission_registry,
    project_acl,
    skill_service,
    storage,
    storage_fake,
    task_service,
    user_service,
    zip_inspect,
)


def _u(prefix: str = "covs") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _insert(model_cls, **kwargs):
    async with async_session() as db:
        row = model_cls(**kwargs)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def _purge(model_cls, *conditions) -> None:
    async with async_session() as db:
        await db.execute(delete(model_cls).where(*conditions))
        await db.commit()


# ─── 设备信誉 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_device_risk_assess_reasons_and_levels(monkeypatch):
    from app.models.device_trust import DeviceTrust

    async def _counts(key, window):
        return 3 if "ip:" in key else 2

    monkeypatch.setattr(device_risk, "rate_limit_count", _counts)
    device = _u("dev")
    row = await _insert(
        DeviceTrust,
        device_hash=device_risk.hash_device(device),
        trust_score=10.0,
        success_count=0,
        failure_count=0,
    )
    try:
        async with async_session() as db:
            risk = await device_risk.assess(db, client_id="1.2.3.4", device_id=device)
        assert risk["level"] == "deny"
        assert any(r.startswith("ip_failures=") for r in risk["reasons"])
        assert any(r.startswith("device_failures=") for r in risk["reasons"])
        assert any(r.startswith("low_trust=") for r in risk["reasons"])
    finally:
        await _purge(DeviceTrust, DeviceTrust.id == row.id)


@pytest.mark.asyncio
async def test_device_risk_backend_unavailable(monkeypatch):
    from app.core.redis_client import RateLimitBackendUnavailable

    async def _unavailable(*args, **kwargs):
        raise RateLimitBackendUnavailable("down")

    monkeypatch.setattr(device_risk, "rate_limit_count", _unavailable)
    async with async_session() as db:
        risk = await device_risk.assess(db, client_id="x", device_id="")
    assert risk["level"] == "high"


@pytest.mark.asyncio
async def test_device_risk_record_success_failure_errors(monkeypatch):
    from app.models.device_trust import DeviceTrust

    device = _u("dev")
    row = await _insert(
        DeviceTrust,
        device_hash=device_risk.hash_device(device),
        trust_score=50.0,
        success_count=0,
        failure_count=0,
    )
    try:
        async with async_session() as db:
            await device_risk.record_success(db, device, "1.1.1.1")
            await device_risk.record_failure(db, device, "1.1.1.1")
        async with async_session() as db:
            fresh = (
                await db.execute(select(DeviceTrust).where(DeviceTrust.id == row.id))
            ).scalar_one()
            assert fresh.trust_score == 42.0

        # commit 抛错时回滚并只记 warning
        class _BrokenSession:
            async def execute(self, *args, **kwargs):
                return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: row))

            async def commit(self):
                raise RuntimeError("commit failed")

            async def rollback(self):
                self.rolled_back = True

        broken = _BrokenSession()
        await device_risk.record_success(broken, device, "")
        await device_risk.record_failure(broken, device, "")
        assert broken.rolled_back
    finally:
        await _purge(DeviceTrust, DeviceTrust.id == row.id)


# ─── 意图服务 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intent_parse_failure_marks_failed(monkeypatch):
    from app.models.intent import Intent

    async def _boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(intent_service, "parse_intent", _boom)
    async with async_session() as db:
        intent = await intent_service.create_intent(db, _u("需求"), owner_id="u1")
    assert intent.status == "failed"
    await _purge(Intent, Intent.id == intent.id)


@pytest.mark.asyncio
async def test_intent_cancel_marks_failed(monkeypatch):
    from app.models.intent import Intent

    marked: list[tuple[str, str]] = []

    async def _cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    async def _mark(intent_id, reason):
        marked.append((intent_id, reason))

    monkeypatch.setattr(intent_service, "parse_intent", _cancelled)
    monkeypatch.setattr(intent_service, "_mark_intent_failed", _mark)
    async with async_session() as db:
        with pytest.raises(asyncio.CancelledError):
            await intent_service.create_intent(db, _u("需求"), owner_id="u1")
    assert marked
    await _purge(Intent, Intent.id == marked[0][0])


# ─── 项目 ACL ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_project_acl_guards_and_transfer():
    from app.models.permission import ProjectAcl
    from app.models.project import Project

    project = await _insert(
        Project,
        name=_u("p"),
        owner_id="old-owner",
        files=[],
        file_count=0,
        total_size=0,
    )
    try:
        async with async_session() as db:
            current = await db.get(Project, project.id)
            with pytest.raises(ValueError):
                await project_acl.grant(db, current.id, "group", "x", "read")
            with pytest.raises(ValueError):
                await project_acl.grant(db, current.id, "user", "x", "root")
            assert await project_acl.granted_project_ids(db, {"id": "", "role": ""}) == []
            assert await project_acl.has_access(db, current, {"id": "", "role": ""}) is False

            await project_acl.grant(db, current.id, "user", "old-owner", "read")
            with pytest.raises(HTTPException) as exc:
                await project_acl.require_access(
                    db, current, {"id": "stranger", "role": "user"}, "manage"
                )
            assert exc.value.status_code == 404

            await project_acl.transfer_owner(db, current, "new-owner")
            rows = (
                await db.execute(
                    select(ProjectAcl).where(ProjectAcl.project_id == current.id)
                )
            ).scalars().all()
            assert rows == []
        async with async_session() as db:
            fresh = await db.get(Project, project.id)
            assert fresh.owner_id == "new-owner"
    finally:
        await _purge(ProjectAcl, ProjectAcl.project_id == project.id)
        await _purge(Project, Project.id == project.id)


# ─── 审计链 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_chain_empty_verify():
    from app.models.audit_log import AuditLog
    from app.models.config import SystemConfig

    async with async_session() as db:
        await db.execute(delete(AuditLog))
        await db.execute(delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY))
        await db.commit()
        empty = await audit_chain.verify(db)
        assert empty["valid"] is True and empty["checked"] == 0


@pytest.mark.asyncio
async def test_audit_chain_purge_anchor_branches():
    from app.models.audit_log import AuditLog
    from app.models.config import SystemConfig

    await _purge(AuditLog, AuditLog.created_at < _now())
    old = AuditLog(
        id=_u("a"),
        actor_id="u",
        actor_name="n",
        actor_role="admin",
        action="OLD",
        target_type="t",
        target_id="",
        detail="",
        status_code=200,
        ip="",
        request_id="",
        created_at=_now() - timedelta(days=30),
        updated_at=_now(),
    )
    async with async_session() as db:
        db.add(old)
        await db.commit()
        await audit_chain.seal(db, old)
        await db.commit()
        result = await audit_chain.purge_old(db, 0)
        assert result["deleted"] == 1
        assert result["anchor"] == old.hash
        # 锚点已存在：走更新分支
        await audit_chain._upsert_anchor(db, "next-anchor")
        await db.commit()
        anchor = (
            await db.execute(
                select(SystemConfig.value).where(
                    SystemConfig.key == audit_chain.ANCHOR_KEY
                )
            )
        ).scalar_one()
        assert anchor == "next-anchor"
        await db.execute(
            delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY)
        )
        await db.commit()


# ─── 智能体服务 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_service_refresh_and_activate():
    from app.models.agent import Agent

    no_heartbeat = await _insert(
        Agent,
        name=_u("agent"),
        type="code",
        model="",
        api_format="openai_chat",
        api_key_hash="",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="",
        endpoint="",
        status="online",
        owner_id=None,
    )
    pending = await _insert(
        Agent,
        name=_u("agent"),
        type="code",
        model="",
        api_format="openai_chat",
        api_key_hash="",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="",
        endpoint="",
        status="pending",
        owner_id=None,
    )
    try:
        async with async_session() as db:
            changed = await agent_service.refresh_all_agent_status(db, force=True)
            assert changed >= 1
            assert await agent_service.activate_all_agents(db) == 0
        async with async_session() as db:
            fresh = await db.get(Agent, no_heartbeat.id)
            assert fresh.status == "offline"
    finally:
        await _purge(Agent, Agent.id.in_([no_heartbeat.id, pending.id]))
    assert agent_service._ensure_naive(datetime.now(timezone.utc)).tzinfo is None
    assert agent_service._ensure_naive(None) is None


def test_agent_service_schedule_pending(monkeypatch):
    fake = SimpleNamespace(done=lambda: False)
    monkeypatch.setattr(agent_service, "_rebuild_task", fake)
    monkeypatch.setattr(agent_service, "_rebuild_pending", False)
    agent_service.schedule_discovery_index_rebuild()
    assert agent_service._rebuild_pending is True
    monkeypatch.setattr(agent_service, "_rebuild_task", None)
    monkeypatch.setattr(agent_service, "_rebuild_pending", False)


# ─── 技能 / 存储 / 用户 / 自动扩缩容 ────────────────────────────────


@pytest.mark.asyncio
async def test_skill_service_direct_crud():
    from app.models.skill import SkillConfig
    from app.schemas.skill import SkillConfigCreate, SkillConfigUpdate

    name = _u("skill").replace("-", "_")
    async with async_session() as db:
        skill = await skill_service.create_skill(
            db, SkillConfigCreate(name=name, display_name="d", content="c")
        )
        updated = await skill_service.update_skill(
            db, skill.id, SkillConfigUpdate(description="changed")
        )
        assert updated.description == "changed"
        toggled = await skill_service.toggle_skill(db, skill.id)
        assert toggled is not None
        assert await skill_service.delete_skill(db, skill.id) is True
    await _purge(SkillConfig, SkillConfig.name == name)


def test_storage_fake_put_file_and_lifecycle(tmp_path):
    fake = storage_fake.FakeOssStorage(bucket="b", prefix="p")
    src = tmp_path / "a.bin"
    src.write_bytes(b"data")
    obj = fake.put_file("k/a.bin", src)
    assert obj.size == 4 and fake.exists("k/a.bin")
    assert fake.health()["ok"] is True
    assert fake.setup_lifecycle_rule(3)["ok"] is True
    assert storage.BaseStorage().url_for("k") is None


@pytest.mark.asyncio
async def test_user_service_direct_updates(monkeypatch):
    from app.models.user import User

    user = await _insert(
        User,
        username=_u("u"),
        password_hash="x",
        nickname="n",
        role="user",
        status="active",
    )
    try:
        async with async_session() as db:
            email = await user_service.update_notification_email(
                db, user.id, "a@b.com"
            )
            assert email["email"] == "a@b.com"
            status = await user_service.update_user_status(db, user.id, "disabled")
            assert status["status"] == "disabled"
            role = await user_service.update_user_role(db, user.id, "biz_admin")
            assert role["role"] == "biz_admin"
    finally:
        await _purge(User, User.id == user.id)


@pytest.mark.asyncio
async def test_autoscaler_queue_depth():
    async with async_session() as db:
        depth = await autoscaler.queue_depth(db)
    assert depth >= 0


def test_task_service_plan_node_id_collision():
    subtasks = [{"node_id": "plan_0", "dependencies": []}]
    out = task_service._prepend_plan_node(subtasks, "需求", True)
    assert out[0]["node_id"] == "plan_1"
    assert task_service._prepend_plan_node(subtasks, "需求", False) is subtasks
    assert task_service._prepend_plan_node([], "需求", True) == []


# ─── 邮件通知 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_email_log_delivery_failure(monkeypatch):
    class _BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.db.async_session", lambda: _BrokenSession())
    await email_notifier._log_delivery("a@b.com", "s", "failed", 1, "err")


@pytest.mark.asyncio
async def test_email_notify_query_failure(monkeypatch):
    monkeypatch.setattr(email_notifier, "email_enabled", lambda: True)

    class _Db:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("query failed")

    ok = await email_notifier.notify_task_terminal(
        _Db(), SimpleNamespace(owner_id="u1", id="t1", title="x"), "failed"
    )
    assert ok is False


# ─── ZIP 内容检查 ────────────────────────────────────────────────────


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_inspect_nested_bad_and_oversize(tmp_path, monkeypatch):
    inner_bad = tmp_path / "outer.zip"
    inner_bad.write_bytes(_zip_bytes({"inner.zip": b"not-a-zip"}))
    result = zip_inspect.inspect_zip_safety(inner_bad)
    assert result["entries"] == 1

    monkeypatch.setattr(zip_inspect, "MAX_NESTED_READ_BYTES", 4)
    inner_big = tmp_path / "outer2.zip"
    inner_big.write_bytes(
        _zip_bytes({"inner.zip": _zip_bytes({"a.txt": b"hello"})})
    )
    with pytest.raises(HTTPException) as exc:
        zip_inspect.inspect_zip_safety(inner_big)
    assert exc.value.status_code == 413


def test_zip_inspect_executable_content_and_bad_outer(tmp_path):
    exe = tmp_path / "exe.zip"
    exe.write_bytes(_zip_bytes({"payload.txt": b"MZ\x90\x00"}))
    with pytest.raises(HTTPException) as exc:
        zip_inspect.inspect_zip_safety(exe)
    assert exc.value.status_code == 400

    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"plain")
    with pytest.raises(HTTPException):
        zip_inspect.inspect_zip_safety(bad)


# ─── 权限注册表 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_permission_registry_branches(monkeypatch):
    async with async_session() as db:
        await permission_registry.seed_builtin_points(db)
        await permission_registry.invalidate()

    cached = [
        {"prefix": "/cov/write", "method_scope": "WRITE", "permission": "cov:write"},
        {"prefix": "/cov/all", "method_scope": "ALL", "permission": ""},
    ]
    permission_registry._rules_cache = cached
    assert permission_registry.dynamic_required_permission("/cov/write", "GET") == (
        False,
        None,
    )
    assert permission_registry.dynamic_required_permission("/cov/write", "POST") == (
        True,
        "cov:write",
    )
    assert permission_registry.dynamic_required_permission("/cov/all/x", "GET") == (
        True,
        None,
    )
    permission_registry._rules_cache = None

    class _PubSub:
        def __init__(self):
            self._messages = [{"type": "message", "data": "1"}]
            self.closed = False

        async def subscribe(self, channel):
            return None

        async def listen(self):
            for item in self._messages:
                yield item

        async def aclose(self):
            self.closed = True

    class _Redis:
        def pubsub(self):
            return _PubSub()

    async def _get_pubsub_redis():
        return _Redis()

    # 订阅必须走 pubsub 专用池：业务池默认 5 秒读超时会把空闲订阅打断
    monkeypatch.setattr("app.core.redis_client.get_pubsub_redis", _get_pubsub_redis)
    await permission_registry.subscribe_invalidation()
    assert permission_registry._rules_cache is None

    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr("app.core.redis_client.get_pubsub_redis", _boom)
    await permission_registry.subscribe_invalidation()


@pytest.mark.asyncio
async def test_subscribe_invalidation_resilient_reconnects(monkeypatch):
    """订阅包装层：失败后睡 5 秒重连，取消时向上传播，不再静默永久退出。"""
    import asyncio as _asyncio

    calls = {"n": 0}
    sleeps: list[float] = []

    async def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        raise _asyncio.CancelledError()

    async def _sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr(permission_registry, "subscribe_invalidation", _flaky)
    monkeypatch.setattr(permission_registry.asyncio, "sleep", _sleep)
    with pytest.raises(_asyncio.CancelledError):
        await permission_registry.subscribe_invalidation_resilient()
    assert calls["n"] == 2
    assert sleeps == [5]


# ─── 维护任务默认会话 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_maintenance_default_factories(monkeypatch):
    # run_upload_gc 自带节流（_LAST_UPLOAD_GC）与 Redis 锁：同一进程里前一个
    # 用例跑过 GC 后，这里会直接返回 {}，断言就随执行顺序时绿时红。
    # 用"很久以前"的节拍 + 固定锁把这一步变确定，默认 session factory 仍走真实实现。
    import app.core.redis_client as rc

    monkeypatch.setattr(maintenance.settings, "upload_gc_enabled", True)
    monkeypatch.setitem(maintenance._LAST_UPLOAD_GC, "monotonic", -10**9)

    async def _tok(*_a, **_k):
        return "t"

    async def _release(*_a, **_k):
        return True

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)

    stats = await maintenance.message_stats()
    assert "total" in stats
    token_stats = await maintenance.purge_refresh_tokens(dry_run=True)
    assert "expired" in token_stats
    upload_stats = await maintenance.run_upload_gc()
    assert "removed_sessions" in upload_stats


# ─── 认证服务边界 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_register_duplicate_username_conflicts(monkeypatch, seed_users):
    from app.models.agent import Agent
    from app.models.user import User

    monkeypatch.setattr(auth_service.settings, "allow_registration", True)
    monkeypatch.setattr(auth_service.settings, "registration_email_domains", "")

    async def _no_limit(*args, **kwargs):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _no_limit)
    username = _u("dup").replace("-", "")[:30]
    async with async_session() as db:
        await auth_service.register(db, username, "Passw0rd!", nickname="n")
    try:
        async with async_session() as db:
            with pytest.raises(HTTPException) as exc:
                await auth_service.register(db, username, "Passw0rd!", nickname="n")
        assert exc.value.status_code == 400
    finally:
        from app.models.refresh_token import RefreshToken

        user = await _session_query(User, User.username == username)
        if user:
            await _purge(Agent, Agent.owner_id == user.id)
            await _purge(RefreshToken, RefreshToken.user_id == user.id)
        await _purge(User, User.username == username)


@pytest.mark.asyncio
async def test_refresh_rotation_conflict(monkeypatch, seed_users):
    from app.models.refresh_token import RefreshToken
    from app.models.user import User

    username = _u("rot").replace("-", "")[:30]
    async with async_session() as db:
        tokens = await auth_service.register(db, username, "Passw0rd!", nickname="n")
        await db.commit()
    refresh_token = tokens["refresh_token"]

    real_execute = AsyncSession.execute

    async def _fake_execute(self, statement, *args, **kwargs):
        from sqlalchemy.sql.dml import Update

        if isinstance(statement, Update) and "refresh_tokens" in str(statement):
            return SimpleNamespace(rowcount=0)
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _fake_execute)
    try:
        async with async_session() as db:
            with pytest.raises(HTTPException) as exc:
                await auth_service.refresh(db, refresh_token)
        assert exc.value.status_code == 401
    finally:
        monkeypatch.setattr(AsyncSession, "execute", real_execute)
        from app.models.agent import Agent

        user = (
            await _session_query(User, User.username == username)
        )
        if user:
            await _purge(Agent, Agent.owner_id == user.id)
            await _purge(RefreshToken, RefreshToken.user_id == user.id)
            await _purge(User, User.id == user.id)


async def _session_query(model_cls, condition):
    async with async_session() as db:
        return (
            await db.execute(select(model_cls).where(condition))
        ).scalars().first()
