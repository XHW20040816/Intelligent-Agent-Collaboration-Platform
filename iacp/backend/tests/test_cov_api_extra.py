"""API 路由行覆盖率补充（管理端点与边界分支）。

覆盖上一轮未触达的管理类接口：ops / storage_admin / permission_admin /
roles / conflicts / audit_logs / users / config / tasks / pro / skills /
intents / messages。所有外部依赖打桩，数据使用唯一键自建自清。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.db import async_session, engine
from app.main import app

BASE = "http://testserver"


def _u(prefix: str = "covx") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _device_headers() -> dict:
    return {"X-Device-Id": f"covx-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client: httpx.AsyncClient, username: str, password: str) -> None:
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


@pytest_asyncio.fixture
async def demo_client(seed_users):
    async with _make_client() as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client
    await engine.dispose()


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


# ─── ops 指标 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ops_metrics_admin_and_forbidden(demo_client, admin_client):
    from app.models.intent import Intent
    from app.models.pro import IdempotencyRecord, OutboxEvent
    from app.models.task import Task

    intent = await _insert(Intent, user_input=_u("intent"), owner_id=None, status="parsed")
    task = await _insert(
        Task,
        intent_id=intent.id,
        owner_id=None,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
        runtime_profile="pro",
    )
    event = await _insert(
        OutboxEvent,
        event_id=_u("evt"),
        event_type="execution.requested",
        aggregate_id=task.id,
        partition_key=task.id,
        status="published",
        published_at=_now(),
    )
    record = await _insert(
        IdempotencyRecord,
        idempotency_key=_u("idem"),
        status="completed",
    )
    try:
        forbidden = await demo_client.get("/api/v1/ops/metrics")
        assert forbidden.status_code == 403

        resp = await admin_client.get("/api/v1/ops/metrics")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "tasks_by_profile" in body
        assert "outbox" in body
        assert body["idempotency_records"] >= 1
        bucket = body["tasks_by_profile"].get("pro")
        assert bucket and bucket["total"] >= 1
    finally:
        await _purge(IdempotencyRecord, IdempotencyRecord.idempotency_key == record.idempotency_key)
        await _purge(OutboxEvent, OutboxEvent.event_id == event.event_id)
        await _purge(Task, Task.id == task.id)
        await _purge(Intent, Intent.id == intent.id)


# ─── 存储管理 ────────────────────────────────────────────────────────


class _FakeStorage:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def list_trash(self):
        return [{"key": "trash/a.zip"}]

    def delete(self, key: str, days: int):
        if key == "missing":
            from app.services.storage import StorageError

            raise StorageError("对象不存在")
        self.deleted.append(key)
        return {"key": key, "retention_days": days}

    def restore(self, key: str):
        if key == "missing":
            from app.services.storage import StorageError

            raise StorageError("对象不存在")
        return {"key": key, "restored": True}

    def purge_expired(self, days: int):
        return {"purged": 0, "retention_days": days}

    def setup_lifecycle_rule(self, days: int):
        return {"days": days}

    def health(self):
        return {"backend": "fake", "ok": True}


@pytest.mark.asyncio
async def test_storage_admin_endpoints(admin_client, monkeypatch):
    import app.api.v1.storage_admin as mod

    fake = _FakeStorage()
    monkeypatch.setattr(mod, "get_storage", lambda: fake)
    monkeypatch.setattr(mod, "build_storage", lambda: fake)

    assert (await admin_client.get("/api/v1/admin/storage/trash")).status_code == 200
    assert (await admin_client.post("/api/v1/admin/storage/trash", json={})).status_code == 400
    assert (
        await admin_client.post("/api/v1/admin/storage/trash", json={"key": "missing"})
    ).status_code == 404
    ok = await admin_client.post("/api/v1/admin/storage/trash", json={"key": "trash/x.zip"})
    assert ok.status_code == 200 and ok.json()["key"] == "trash/x.zip"

    assert (await admin_client.post("/api/v1/admin/storage/restore", json={})).status_code == 400
    assert (
        await admin_client.post("/api/v1/admin/storage/restore", json={"key": "missing"})
    ).status_code == 404
    assert (
        await admin_client.post("/api/v1/admin/storage/restore", json={"key": "trash/x.zip"})
    ).json()["restored"] is True

    assert (await admin_client.post("/api/v1/admin/storage/purge")).status_code == 200
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": 3})
    ).json()["days"] == 3
    # 非法 days（非数字 / 越界）在接口层 400，不再抛 ValueError 变 500
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": "abc"})
    ).status_code == 400
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": 0})
    ).status_code == 400
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": 99999})
    ).status_code == 400
    # 缺省 / null / 空串回落 7 天；布尔值不是合法天数
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={})
    ).json()["days"] == 7
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": ""})
    ).json()["days"] == 7
    assert (
        await admin_client.post("/api/v1/admin/storage/lifecycle", json={"days": True})
    ).status_code == 400
    health = await admin_client.get("/api/v1/admin/storage/health")
    assert health.status_code == 200 and health.json()["backend"] == "fake"


# ─── 权限点与路径规则 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_permission_admin_crud(admin_client):
    from app.services import permission_registry

    point_key = _u("cov:point")
    created = await admin_client.post(
        "/api/v1/admin/permissions",
        json={"key": point_key, "label": "覆盖测试", "resource": "cov"},
    )
    assert created.status_code == 200, created.text
    assert (await admin_client.get("/api/v1/admin/permissions")).status_code == 200
    assert (
        await admin_client.post("/api/v1/admin/permissions", json={"key": ""})
    ).status_code == 400
    assert (
        await admin_client.delete(f"/api/v1/admin/permissions/{point_key}")
    ).status_code == 200
    assert (
        await admin_client.delete(f"/api/v1/admin/permissions/{point_key}")
    ).status_code == 404

    # 路径规则：受保护前缀/禁用规则被拒绝，正常规则可增删
    assert (
        await admin_client.post(
            "/api/v1/admin/path-rules",
            json={"prefix": "/api/v1/agents", "method_scope": "ALL", "permission": "x"},
        )
    ).status_code == 400
    assert (
        await admin_client.post(
            "/api/v1/admin/path-rules",
            json={"prefix": "/cov", "method_scope": "BAD"},
        )
    ).status_code == 400
    rule = await admin_client.post(
        "/api/v1/admin/path-rules",
        json={"prefix": _u("/cov/rule"), "method_scope": "GET", "permission": "cov:read"},
    )
    assert rule.status_code == 200, rule.text
    rule_id = rule.json()["id"]
    assert (await admin_client.get("/api/v1/admin/path-rules")).status_code == 200
    assert (
        await admin_client.delete(f"/api/v1/admin/path-rules/{rule_id}")
    ).status_code == 200
    assert (
        await admin_client.delete(f"/api/v1/admin/path-rules/{rule_id}")
    ).status_code == 404
    await permission_registry.invalidate()


# ─── 角色管理 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_roles_crud_and_conflicts(admin_client, seed_users):
    from app.core import permissions as perm_mod
    from app.models.role import Role
    from app.models.user import User

    role_name = _u("cov_role").lower().replace("-", "_")
    try:
        assert (
            await admin_client.post(
                "/api/v1/roles",
                json={"name": "user", "permissions": []},
            )
        ).status_code == 400
        assert (
            await admin_client.post(
                "/api/v1/roles",
                json={"name": role_name, "permissions": ["unknown:perm"]},
            )
        ).status_code == 400
        created = await admin_client.post(
            "/api/v1/roles",
            json={"name": role_name, "label": "覆盖角色", "permissions": ["agent:manage"]},
        )
        assert created.status_code == 200, created.text
        assert (
            await admin_client.post(
                "/api/v1/roles",
                json={"name": role_name, "permissions": []},
            )
        ).status_code == 409
        assert (
            await admin_client.put(
                "/api/v1/roles/admin", json={"name": "admin", "permissions": []}
            )
        ).status_code == 400
        assert (
            await admin_client.put(
                f"/api/v1/roles/{role_name}", json={"name": role_name, "permissions": []}
            )
        ).status_code == 200
        assert (
            await admin_client.put(
                f"/api/v1/roles/{_u('missing')}",
                json={"name": "missing", "permissions": []},
            )
        ).status_code == 404

        # 角色被用户占用时禁止删除
        temp_user = await _insert(
            User,
            username=_u("roleuser"),
            password_hash="x",
            nickname="role-user",
            role=role_name,
            status="active",
        )
        try:
            assert (
                await admin_client.delete(f"/api/v1/roles/{role_name}")
            ).status_code == 409
        finally:
            await _purge(User, User.id == temp_user.id)

        assert (await admin_client.delete(f"/api/v1/roles/{role_name}")).status_code == 200
        assert (await admin_client.delete(f"/api/v1/roles/{role_name}")).status_code == 404
    finally:
        await _purge(Role, Role.name == role_name)
        perm_mod.remove_custom_role(role_name)


# ─── 竞速冲突 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_race_conflict_list_and_resolve(admin_client):
    from app.models.race_conflict import RaceConflict

    row = await _insert(
        RaceConflict,
        task_id=_u("task"),
        path="src/a.py",
        status="pending",
        detail={"note": "x"},
    )
    try:
        listed = await admin_client.get("/api/v1/admin/race-conflicts")
        assert listed.status_code == 200
        assert any(item["id"] == row.id for item in listed.json()["items"])
        assert listed.json()["total"] >= 1
        assert (
            await admin_client.get("/api/v1/admin/race-conflicts?status=all")
        ).status_code == 200
        # 分页参数越界在参数校验层直接 422，不再落到 SQL 变 500 或整表拉取
        assert (
            await admin_client.get("/api/v1/admin/race-conflicts?page=0")
        ).status_code == 422
        assert (
            await admin_client.get("/api/v1/admin/race-conflicts?page_size=10000")
        ).status_code == 422
        assert (
            await admin_client.post(
                f"/api/v1/admin/race-conflicts/{uuid.uuid4()}/resolve",
                json={"resolution": "winner"},
            )
        ).status_code == 404
        assert (
            await admin_client.post(
                f"/api/v1/admin/race-conflicts/{row.id}/resolve",
                json={"resolution": "bad"},
            )
        ).status_code == 400
        resolved = await admin_client.post(
            f"/api/v1/admin/race-conflicts/{row.id}/resolve",
            json={"resolution": "loser"},
        )
        assert resolved.status_code == 200
        assert resolved.json()["status"] == "resolved"
    finally:
        await _purge(RaceConflict, RaceConflict.id == row.id)


# ─── 审计日志 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_verify_and_purge(admin_client):
    verify = await admin_client.get("/api/v1/audit-logs/chain/verify")
    assert verify.status_code == 200, verify.text
    purge = await admin_client.post("/api/v1/audit-logs/purge?days=3650")
    assert purge.status_code == 200, purge.text


# ─── 用户管理 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_users_me_and_admin_operations(demo_client, admin_client):
    from app.models.user import User
    from app.services.auth_service import _hash_password

    me = await demo_client.get("/api/v1/users/me")
    assert me.status_code == 200 and me.json()["role"] == "user"
    email = await demo_client.put(
        "/api/v1/users/me/notification-email",
        json={"email": f"{uuid.uuid4().hex[:6]}@example.com"},
    )
    assert email.status_code == 200

    temp = await _insert(
        User,
        username=_u("user"),
        password_hash=await asyncio.to_thread(_hash_password, "Temp@12345"),
        nickname="temp",
        role="user",
        status="active",
    )
    try:
        assert (await admin_client.get("/api/v1/users")).status_code == 200
        detail = await admin_client.get(f"/api/v1/users/{temp.id}")
        assert detail.status_code == 200
        status_resp = await admin_client.put(
            f"/api/v1/users/{temp.id}/status", json={"status": "disabled"}
        )
        assert status_resp.status_code == 200
        me_id = (await admin_client.get("/api/v1/users/me")).json()["id"]
        assert (
            await admin_client.put(
                f"/api/v1/users/{me_id}/role", json={"role": "biz_admin"}
            )
        ).status_code == 400
        role_resp = await admin_client.put(
            f"/api/v1/users/{temp.id}/role", json={"role": "biz_admin"}
        )
        assert role_resp.status_code == 200
        reset = await admin_client.post(f"/api/v1/users/{temp.id}/reset-password")
        assert reset.status_code == 200
    finally:
        await _purge(User, User.id == temp.id)


# ─── 批量激活 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_config_activate_all(admin_client):
    resp = await admin_client.post("/api/v1/config/activate-all")
    assert resp.status_code == 200
    assert "activated" in resp.json()


# ─── 任务幂等与归属 ──────────────────────────────────────────────────


def _fake_task(intent_id: str, owner_id: str, status: str = "pending"):
    return SimpleNamespace(
        id=_u("task"),
        intent_id=intent_id,
        owner_id=owner_id,
        dag_definition={"nodes": [], "edges": []},
        subtasks=[],
        status=status,
        runtime_profile="flash",
        engine_version="flash-dag-v1",
        execution_id=_u("exec"),
        trace_id=None,
        state_version=0,
        created_at=_now(),
    )


@pytest.mark.asyncio
async def test_tasks_idempotency_and_access(demo_client, admin_client, seed_users, monkeypatch):
    import app.api.v1.tasks as tasks_mod
    from app.models.intent import Intent
    from app.models.pro import IdempotencyRecord
    from app.pro import idempotency

    demo_id = (await demo_client.get("/api/v1/users/me")).json()["id"]
    intent = await _insert(Intent, user_input=_u("intent"), owner_id=demo_id, status="parsed")
    foreign = await _insert(Intent, user_input=_u("intent"), owner_id="someone-else", status="parsed")
    task = _fake_task(intent.id, demo_id)
    keys: list[str] = []

    async def _fake_create(db, intent_id, **kwargs):
        return task

    async def _fake_get(db, task_id):
        return task

    monkeypatch.setattr(tasks_mod, "create_task_from_intent", _fake_create)
    monkeypatch.setattr(tasks_mod, "get_task", _fake_get)

    try:
        assert (
            await demo_client.post("/api/v1/tasks", json={"intent_id": uuid.uuid4().hex})
        ).status_code == 404
        assert (
            await demo_client.post("/api/v1/tasks", json={"intent_id": foreign.id})
        ).status_code == 404

        key = _u("idem")
        keys.append(f"api:task:{demo_id}:{key}")
        first = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": key},
        )
        assert first.status_code == 201, first.text
        again = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": key},
        )
        assert again.status_code == 201 and again.json()["id"] == task.id
        conflict = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id, "runtime_profile": "pro"},
            headers={"Idempotency-Key": key},
        )
        assert conflict.status_code == 409

        # 正在处理中的幂等记录：直接 409
        processing_key = _u("idem")
        keys.append(f"api:task:{demo_id}:{processing_key}")
        await _insert(
            IdempotencyRecord,
            idempotency_key=f"api:task:{demo_id}:{processing_key}",
            request_hash="x",
            status="processing",
        )
        busy = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": processing_key},
        )
        assert busy.status_code == 409

        # begin 抢锁失败分支
        async def _not_first(db, key_, req_hash=None, owner_id=None):
            return None, False

        monkeypatch.setattr(idempotency, "begin", _not_first)
        lost = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": _u("idem")},
        )
        assert lost.status_code == 409
        monkeypatch.undo()

        # ValueError / 通用异常都要释放幂等记录
        async def _raise_value(db, intent_id, **kwargs):
            raise ValueError("非法 DAG")

        monkeypatch.setattr(tasks_mod, "create_task_from_intent", _raise_value)
        vkey = _u("idem")
        keys.append(f"api:task:{demo_id}:{vkey}")
        bad = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": vkey},
        )
        assert bad.status_code == 400

        async def _raise_any(db, intent_id, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(tasks_mod, "create_task_from_intent", _raise_any)
        ekey = _u("idem")
        keys.append(f"api:task:{demo_id}:{ekey}")
        failed = await demo_client.post(
            "/api/v1/tasks",
            json={"intent_id": intent.id},
            headers={"Idempotency-Key": ekey},
        )
        assert failed.status_code == 500

        assert (await demo_client.get("/api/v1/tasks")).status_code == 200
        foreign_task = _fake_task(foreign.id, "someone-else")
        monkeypatch.setattr(tasks_mod, "get_task", lambda db, tid: _fake_other(foreign_task))
        assert (
            await demo_client.get(f"/api/v1/tasks/{foreign_task.id}")
        ).status_code == 404
    finally:
        await _purge(IdempotencyRecord, IdempotencyRecord.idempotency_key.in_(keys))
        await _purge(Intent, Intent.id.in_([intent.id, foreign.id]))


async def _fake_other(task):
    return task


async def _async_value(value):
    return value


# ─── Pro 扩展接口 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pro_endpoints_and_model_config(demo_client, monkeypatch):
    import app.api.v1.pro as pro_mod

    async def _fake_plan(topic, context, caller, max_rounds=3, model_config=None):
        return {"topic": topic, "rounds": max_rounds, "model": model_config}

    async def _fake_doc(description, context, caller, filename=None, model_config=None):
        return {"description": description, "filename": filename}

    monkeypatch.setattr(pro_mod, "plan_with_review", _fake_plan)
    monkeypatch.setattr(pro_mod, "generate_document", _fake_doc)
    monkeypatch.setattr(pro_mod, "autogen_available", lambda: True)
    monkeypatch.setattr(pro_mod, "crewai_available", lambda: True)

    plan = await demo_client.post(
        "/api/v1/pro/plans/draft", json={"topic": "设计一个秒杀系统", "max_rounds": 2}
    )
    assert plan.status_code == 200 and plan.json()["rounds"] == 2
    doc = await demo_client.post(
        "/api/v1/pro/documents/generate",
        json={"description": "写一份设计文档", "filename": "a.md"},
    )
    assert doc.status_code == 200 and doc.json()["filename"] == "a.md"

    async def _boom(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(pro_mod, "plan_with_review", _boom)
    monkeypatch.setattr(pro_mod, "generate_document", _boom)
    assert (
        await demo_client.post("/api/v1/pro/plans/draft", json={"topic": "主题内容"})
    ).status_code == 503
    assert (
        await demo_client.post(
            "/api/v1/pro/documents/generate", json={"description": "文档描述"}
        )
    ).status_code == 503

    # _extension_model_config：未启用 / 依赖缺失 → None；配置解析异常 → None
    async def _raise_missing(db, owner_id=None):
        raise RuntimeError("no config")

    async with async_session() as db:
        assert await pro_mod._extension_model_config(db, False, True) is None
        assert await pro_mod._extension_model_config(db, True, False) is None
        monkeypatch.setattr(
            "app.core.llm_client.resolve_registered_agent_config", _raise_missing
        )
        assert await pro_mod._extension_model_config(db, True, True) is None
        monkeypatch.setattr(
            "app.core.llm_client.resolve_registered_agent_config",
            lambda db, owner_id=None: _async_value({"model": "m"}),
        )
        assert await pro_mod._extension_model_config(db, True, True) == {"model": "m"}

    # _model_caller 走适配层
    import app.pro.llm_adapter as adapter

    async def _fake_config(db):
        return {"provider": "x"}

    async def _fake_completion(config, messages, temperature=0.2):
        return SimpleNamespace(text="ok")

    monkeypatch.setattr("app.core.llm_client.resolve_first_agent_config", _fake_config)
    monkeypatch.setattr(pro_mod, "resolve_first_agent_config", _fake_config)
    monkeypatch.setattr(adapter, "pro_chat_completion", _fake_completion)
    async with async_session() as db:
        caller = pro_mod._model_caller(db)
        assert await caller([{"role": "user", "content": "hi"}]) == "ok"


# ─── 技能 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_skills_triggers_upload_existing_and_missing(admin_client):
    from app.models.skill import SkillConfig

    triggers = await admin_client.get("/api/v1/skills/triggers")
    assert triggers.status_code == 200

    missing = uuid.uuid4().hex
    assert (await admin_client.get(f"/api/v1/skills/{missing}")).status_code == 404
    assert (
        await admin_client.put(f"/api/v1/skills/{missing}", json={"display_name": "x"})
    ).status_code == 404
    assert (await admin_client.delete(f"/api/v1/skills/{missing}")).status_code == 404
    assert (
        await admin_client.post(f"/api/v1/skills/{missing}/toggle")
    ).status_code == 404

    name = _u("cov_skill").replace("-", "_")
    body = (
        "---\n"
        f"name: {name}\n"
        "display_name: 覆盖技能\n"
        "description: 第一版\n"
        "---\n"
        "正文第一版\n"
    ).encode()
    try:
        first = await admin_client.post(
            "/api/v1/skills/upload",
            files={"file": (f"{name}.md", body, "text/markdown")},
        )
        assert first.status_code == 201, first.text
        second_body = body.replace("第一版".encode(), "第二版".encode())
        second = await admin_client.post(
            "/api/v1/skills/upload",
            files={"file": (f"{name}.md", second_body, "text/markdown")},
        )
        assert second.status_code == 201, second.text
        assert second.json()["description"] == "第二版"
    finally:
        await _purge(SkillConfig, SkillConfig.name == name)


# ─── 意图 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intents_idempotency_and_delete_branches(demo_client, monkeypatch):
    import app.api.v1.intents as intents_mod
    from app.models.intent import Intent
    from app.models.message import Message
    from app.models.task import SubTask, Task

    demo_id = (await demo_client.get("/api/v1/users/me")).json()["id"]
    created: list[str] = []

    async def _fake_create(db, user_input, **kwargs):
        row = Intent(
            user_input=user_input,
            owner_id=kwargs.get("owner_id"),
            request_key=kwargs.get("request_key"),
            status="parsed",
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        created.append(row.id)
        return row

    monkeypatch.setattr(intents_mod, "create_intent", _fake_create)

    key = _u("intent-key")
    first = await demo_client.post(
        "/api/v1/intents", json={"user_input": "做一个博客"}, headers={"Idempotency-Key": key}
    )
    assert first.status_code == 201, first.text
    again = await demo_client.post(
        "/api/v1/intents", json={"user_input": "做一个博客"}, headers={"Idempotency-Key": key}
    )
    assert again.status_code == 201 and again.json()["id"] == first.json()["id"]

    unknown_project = await demo_client.post(
        "/api/v1/intents",
        json={"user_input": "挂到不存在的项目", "project_id": uuid.uuid4().hex},
        headers={"Idempotency-Key": _u("intent-key")},
    )
    assert unknown_project.status_code == 404

    async def _integrity(db, *args, **kwargs):
        raise IntegrityError("insert", None, Exception("dup"))

    monkeypatch.setattr(intents_mod, "create_intent", _integrity)
    conflict = await demo_client.post(
        "/api/v1/intents",
        json={"user_input": "并发提交"},
        headers={"Idempotency-Key": _u("intent-key")},
    )
    assert conflict.status_code == 409
    monkeypatch.undo()

    assert (await demo_client.get("/api/v1/intents")).status_code == 200
    assert (await demo_client.get(f"/api/v1/intents/{uuid.uuid4().hex}")).status_code == 404
    assert (await demo_client.delete(f"/api/v1/intents/{uuid.uuid4().hex}")).status_code == 404

    # 运行中的任务禁止删除
    running_intent = await _insert(
        Intent, user_input=_u("intent"), owner_id=demo_id, status="parsed"
    )
    running_task = await _insert(
        Task,
        intent_id=running_intent.id,
        owner_id=demo_id,
        dag_definition={"nodes": [], "edges": []},
        status="running",
    )
    try:
        resp = await demo_client.delete(f"/api/v1/intents/{running_intent.id}")
        assert resp.status_code == 409
    finally:
        await _purge(SubTask, SubTask.task_id == running_task.id)
        await _purge(Task, Task.id == running_task.id)
        await _purge(Intent, Intent.id == running_intent.id)

    # 级联删除：任务 + 子任务 + 群 + 群成员 + 消息
    from app.models.agent import Agent
    from app.models.group import AgentGroup, GroupMember

    cascade_intent = await _insert(
        Intent, user_input=_u("intent"), owner_id=demo_id, status="parsed"
    )
    cascade_task = await _insert(
        Task,
        intent_id=cascade_intent.id,
        owner_id=demo_id,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
    )
    subtask = await _insert(
        SubTask, task_id=cascade_task.id, description="n", status="completed"
    )
    group = await _insert(
        AgentGroup,
        id=_u("grp"),
        task_id=cascade_task.id,
        status="closed",
        charter={},
    )
    cascade_agent = await _insert(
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
        status="offline",
        owner_id=None,
    )
    member = await _insert(
        GroupMember, group_id=group.id, agent_id=cascade_agent.id, status="joined"
    )
    message = await _insert(
        Message,
        msg_id=_u("msg"),
        session_id=cascade_task.id,
        sender_id="orchestrator-01",
        receiver_id="x",
        performative="INFORM",
        content={},
    )
    try:
        deleted = await demo_client.delete(f"/api/v1/intents/{cascade_intent.id}")
        assert deleted.status_code == 200, deleted.text
        async with async_session() as db:
            assert (
                await db.execute(select(Task).where(Task.id == cascade_task.id))
            ).scalar_one_or_none() is None
    finally:
        await _purge(GroupMember, GroupMember.id == member.id)
        await _purge(AgentGroup, AgentGroup.id == group.id)
        await _purge(Agent, Agent.id == cascade_agent.id)
        await _purge(Message, Message.id == message.id)
        await _purge(SubTask, SubTask.id == subtask.id)
        await _purge(Task, Task.id == cascade_task.id)
        await _purge(Intent, Intent.id == cascade_intent.id)
        await _purge(Intent, Intent.id.in_(created))


# ─── 消息与群聊 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_messages_and_groups(demo_client, admin_client, seed_users):
    from app.models.agent import Agent
    from app.models.group import AgentGroup, GroupMember
    from app.models.intent import Intent
    from app.models.message import Message
    from app.models.task import Task

    demo_id = (await demo_client.get("/api/v1/users/me")).json()["id"]
    intent = await _insert(Intent, user_input=_u("intent"), owner_id=demo_id, status="parsed")
    task = await _insert(
        Task,
        intent_id=intent.id,
        owner_id=demo_id,
        dag_definition={"nodes": [], "edges": []},
        status="completed",
    )
    agent = await _insert(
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
        status="offline",
        owner_id=None,
    )
    group = await _insert(
        AgentGroup,
        id=_u("grp"),
        task_id=task.id,
        status="negotiating",
        round=1,
        max_rounds=2,
        llm_calls=3,
        fallback_levels=1,
        charter={
            "protocol": "ioa",
            "levels": {"0": {"status": "formed", "consensus": "ok", "joined": [agent.id]}},
            "help": [{"node": "n1"}],
        },
    )
    member = await _insert(
        GroupMember,
        group_id=group.id,
        agent_id=agent.id,
        role="member",
        status="joined",
        speaks=2,
        last_action={"action": "speak"},
    )
    msg_agent = await _insert(
        Message,
        msg_id=_u("msg"),
        session_id=task.id,
        sender_id=agent.id,
        receiver_id="orchestrator-01",
        performative="INFORM",
        content={"text": "ok"},
        group_id=group.id,
        round=1,
    )
    msg_orch = await _insert(
        Message,
        msg_id=_u("msg"),
        session_id=task.id,
        sender_id="orchestrator-01",
        receiver_id=agent.id,
        performative="REQUEST",
        content={"text": "go"},
        group_id=group.id,
        round=1,
    )
    try:
        messages = await demo_client.get(f"/api/v1/messages?session_id={task.id}")
        assert messages.status_code == 200 and len(messages.json()) == 2

        groups = await demo_client.get("/api/v1/messages/groups")
        assert groups.status_code == 200
        assert any(g["id"] == group.id for g in groups.json())
        assert (await admin_client.get("/api/v1/messages/groups")).status_code == 200

        detail = await demo_client.get(f"/api/v1/messages/groups/{group.id}")
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["levels"][0]["level"] == 0
        senders = {m["sender_name"] for m in body["messages"]}
        assert "群主" in senders and agent.name in senders

        assert (
            await demo_client.get(f"/api/v1/messages/groups/{uuid.uuid4().hex}")
        ).status_code == 404
    finally:
        await _purge(Message, Message.id.in_([msg_agent.id, msg_orch.id]))
        await _purge(GroupMember, GroupMember.id == member.id)
        await _purge(AgentGroup, AgentGroup.id == group.id)
        await _purge(Agent, Agent.id == agent.id)
        await _purge(Task, Task.id == task.id)
        await _purge(Intent, Intent.id == intent.id)
