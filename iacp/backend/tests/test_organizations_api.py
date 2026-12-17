"""组织（多租户）管理面与组织级配额的回归测试。

覆盖四层：
1. 管理面 CRUD（创建/列表/详情/改名/停用/删除、名称冲突、slug 自动避让）；
2. 成员归属（加入、成员上限 429、移除、删除组织只解绑不清人）；
3. 权限（非管理员 403、匿名 401、未知字段 422）；
4. 硬配额（组织模型预算、存储、在途任务；停用/关闭配额时不拦）。
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.main import app
from app.models.billing import LLMUsageRecord
from app.models.intent import Intent
from app.models.organization import OrganizationQuota
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.services import organization_service as orgs
from app.services.storage_quota import StorageQuotaExceeded
from app.services.usage_meter import BudgetExceeded

BASE = "http://testserver"


@asynccontextmanager
async def _db():
    eng = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def session():
    async with _db() as db:
        yield db


def _client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client: httpx.AsyncClient, username: str, password: str) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers={"X-Device-Id": f"org-test-{uuid.uuid4().hex}"},
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with _client() as client:
        await _login(client, "admin", "Admin@12345")
        yield client


@pytest_asyncio.fixture
async def demo_client(seed_users):
    async with _client() as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client


def _name() -> str:
    return f"测试组织-{uuid.uuid4().hex[:8]}"


async def _create_org(client, **payload) -> dict:
    payload.setdefault("name", _name())
    resp = await client.post("/api/v1/organizations", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _org_id_of(session, user_id: str) -> str | None:
    return (
        await session.execute(select(User.org_id).where(User.id == user_id))
    ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_organization_crud_and_permissions(admin_client, demo_client, seed_users):
    org = await _create_org(admin_client, note="第一版")

    # 名称冲突：同一名称不允许建两个组织
    dup = await admin_client.post(
        "/api/v1/organizations", json={"name": org["name"]}
    )
    assert dup.status_code == 409, dup.text

    listed = await admin_client.get("/api/v1/organizations")
    assert listed.status_code == 200
    assert any(o["id"] == org["id"] for o in listed.json()["organizations"])

    detail = await admin_client.get(f"/api/v1/organizations/{org['id']}")
    assert detail.status_code == 200
    assert detail.json()["member_count"] == 0
    assert detail.json()["quota"]["monthly_llm_limit"] is None

    patched = await admin_client.patch(
        f"/api/v1/organizations/{org['id']}",
        json={"status": "suspended", "note": "暂停扩容"},
    )
    assert patched.status_code == 200
    assert patched.json()["status"] == "suspended"
    assert patched.json()["note"] == "暂停扩容"

    bad_status = await admin_client.patch(
        f"/api/v1/organizations/{org['id']}", json={"status": "deleted"}
    )
    assert bad_status.status_code == 422

    quota = await admin_client.put(
        f"/api/v1/organizations/{org['id']}/quotas",
        json={
            "enabled": True,
            "monthly_llm_limit": 12.5,
            "storage_bytes": 4096,
            "max_members": 3,
            "max_inflight_tasks": 2,
        },
    )
    assert quota.status_code == 200, quota.text
    assert quota.json()["monthly_llm_limit"] == 12.5
    assert quota.json()["max_members"] == 3

    usage = await admin_client.get(f"/api/v1/organizations/{org['id']}/usage")
    assert usage.status_code == 200
    assert usage.json()["usage"]["llm_mtd"] == 0
    assert usage.json()["member_count"] == 0

    # 非管理员与匿名都不能进管理面
    forbidden = await demo_client.get("/api/v1/organizations")
    assert forbidden.status_code == 403
    async with _client() as anon:
        assert (await anon.get("/api/v1/organizations")).status_code == 401

    # 未知字段被 schema 拒绝，而不是静默忽略
    extra = await admin_client.post(
        "/api/v1/organizations", json={"name": _name(), "unexpected": 1}
    )
    assert extra.status_code == 422

    deleted = await admin_client.delete(f"/api/v1/organizations/{org['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == org["id"]
    assert (
        await admin_client.get(f"/api/v1/organizations/{org['id']}")
    ).status_code == 404


@pytest.mark.asyncio
async def test_slug_is_unique_with_suffix(admin_client, seed_users):
    slug = f"shared-{uuid.uuid4().hex[:6]}"
    first = await _create_org(admin_client, name=_name(), slug=slug)
    second = await _create_org(admin_client, name=_name(), slug=slug)
    assert first["slug"] == slug
    assert second["slug"] == f"{slug}-2"
    await admin_client.delete(f"/api/v1/organizations/{first['id']}")
    await admin_client.delete(f"/api/v1/organizations/{second['id']}")


@pytest.mark.asyncio
async def test_members_cap_remove_and_detach(admin_client, seed_users):
    _admin, normal = seed_users
    async with _db() as session:
        org = await _create_org(
            admin_client,
            quota={"enabled": True, "max_members": 1},
        )
        extra = User(
            username=f"org-mate-{uuid.uuid4().hex[:8]}",
            password_hash="x",
            nickname="组织备选成员",
            role="user",
            status="active",
        )
        session.add(extra)
        await session.commit()

        joined = await admin_client.put(
            f"/api/v1/organizations/{org['id']}/members/{normal.id}"
        )
        assert joined.status_code == 200
        assert joined.json()["org_id"] == org["id"]

        # 上限 1 人：第二个成员被 429 拒绝，而不是悄悄放行
        full = await admin_client.put(
            f"/api/v1/organizations/{org['id']}/members/{extra.id}"
        )
        assert full.status_code == 429, full.text

        members = await admin_client.get(f"/api/v1/organizations/{org['id']}/members")
        assert [m["id"] for m in members.json()["members"]] == [normal.id]

        removed = await admin_client.delete(
            f"/api/v1/organizations/{org['id']}/members/{normal.id}"
        )
        assert removed.status_code == 200
        assert await _org_id_of(session, normal.id) is None

        # 腾出名额后第二个成员可以加入；删除组织只解绑，不删人
        joined2 = await admin_client.put(
            f"/api/v1/organizations/{org['id']}/members/{extra.id}"
        )
        assert joined2.status_code == 200
        deleted = await admin_client.delete(f"/api/v1/organizations/{org['id']}")
        assert deleted.json()["detached_members"] == 1

        await session.refresh(extra)
        assert extra.org_id is None
        assert await session.get(User, extra.id) is not None
        leftover_quota = (
            await session.execute(
                select(OrganizationQuota).where(OrganizationQuota.org_id == org["id"])
            )
        ).scalars().first()
        assert leftover_quota is None

        await session.execute(delete(User).where(User.id == extra.id))
        await session.commit()


@pytest.mark.asyncio
async def test_org_quota_gates(session, seed_users):
    _admin, normal = seed_users
    org = await orgs.create_org(
        session,
        name=_name(),
        quota={
            "enabled": True,
            "monthly_llm_limit": 1,
            "storage_bytes": 1024,
            "max_inflight_tasks": 1,
        },
    )
    await orgs.assign_member(session, org["id"], normal.id)

    usage_row = LLMUsageRecord(
        owner_id=normal.id,
        model="org-test-model",
        amount=2,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    project = Project(
        id=str(uuid.uuid4()), name="org-quota-project", owner_id=normal.id, total_size=2048
    )
    task = Task(
        id=str(uuid.uuid4()), owner_id=normal.id, status="pending", intent_id=None
    )
    session.add_all([usage_row, project, task])
    await session.commit()

    with pytest.raises(BudgetExceeded):
        await orgs.check_llm_budget(session, normal.id)
    with pytest.raises(StorageQuotaExceeded):
        await orgs.assert_storage_capacity(session, normal.id, 1)
    with pytest.raises(orgs.TaskQuotaExceeded):
        await orgs.assert_task_capacity(session, normal.id)
    # 排除自身后在途数归零：执行引擎 preclaimed 场景不应被自己占满
    await orgs.assert_task_capacity(session, normal.id, exclude_task_id=task.id)

    # 关闭配额开关 = 全部放行（管理面停用不能被代码继续拦）
    await orgs.set_quota(
        session,
        org["id"],
        {
            "enabled": False,
            "monthly_llm_limit": 1,
            "storage_bytes": 1024,
            "max_inflight_tasks": 1,
        },
    )
    await orgs.check_llm_budget(session, normal.id)
    await orgs.assert_storage_capacity(session, normal.id, 10**9)
    await orgs.assert_task_capacity(session, normal.id)

    # 停用组织同样不参与硬门禁（只拦新成员/新任务入口）
    await orgs.set_quota(session, org["id"], {"enabled": True, "max_inflight_tasks": 1})
    await orgs.update_org(session, org["id"], {"status": "suspended"})
    await orgs.assert_task_capacity(session, normal.id)

    await orgs.delete_org(session, org["id"])
    await session.execute(
        delete(LLMUsageRecord).where(LLMUsageRecord.owner_id == normal.id)
    )
    await session.execute(delete(Project).where(Project.id == project.id))
    await session.execute(delete(Task).where(Task.id == task.id))
    await session.commit()
    assert await _org_id_of(session, normal.id) is None


@pytest.mark.asyncio
async def test_org_gates_wired_into_proxy_storage_and_task_api(
    session, admin_client, demo_client, seed_users, monkeypatch
):
    """四个入口都要真的拦：LLM 代理 402、上传 413、建任务 429。"""
    from fastapi import HTTPException

    from app.api.v1 import llm_proxy
    from app.services import storage_quota

    _admin, normal = seed_users
    org = await orgs.create_org(
        session,
        name=_name(),
        quota={
            "enabled": True,
            "monthly_llm_limit": 1,
            "storage_bytes": 1024,
            "max_inflight_tasks": 1,
        },
    )
    await orgs.assign_member(session, org["id"], normal.id)

    session.add(
        LLMUsageRecord(
            owner_id=normal.id,
            model="org-gate-model",
            amount=3,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    project = Project(
        id=str(uuid.uuid4()), name="org-gate-project", owner_id=normal.id, total_size=4096
    )
    intent = Intent(id=str(uuid.uuid4()), user_input="组织配额测试", owner_id=normal.id)
    inflight = Task(
        id=str(uuid.uuid4()), owner_id=normal.id, status="pending", intent_id=intent.id
    )
    session.add_all([project, intent, inflight])
    await session.commit()

    with pytest.raises(HTTPException) as llm_exc:
        await llm_proxy._enforce_budget(session, normal.id)
    assert llm_exc.value.status_code == 402

    # 个人配额关闭时也必须由组织配额拦住上传
    monkeypatch.setattr(settings, "user_storage_quota_bytes", 0)
    with pytest.raises(StorageQuotaExceeded):
        await storage_quota.assert_within_quota(session, normal.id, 0)

    blocked = await demo_client.post("/api/v1/tasks", json={"intent_id": intent.id})
    assert blocked.status_code == 429, blocked.text
    assert "组织在途任务配额" in blocked.json()["detail"]

    await orgs.delete_org(session, org["id"])
    await session.execute(
        delete(LLMUsageRecord).where(LLMUsageRecord.owner_id == normal.id)
    )
    await session.execute(delete(Task).where(Task.id == inflight.id))
    await session.execute(delete(Intent).where(Intent.id == intent.id))
    await session.execute(delete(Project).where(Project.id == project.id))
    await session.commit()
