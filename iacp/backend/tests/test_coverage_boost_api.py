"""覆盖率补充：管理端只读接口冒烟，确保路由主路径被真实执行。

这些用例不追求业务分支穷举，只验证列表/统计/状态类 GET 在管理员上下文下
返回可预期结果（不 5xx），从而覆盖路由函数、查询构造与序列化主路径。
"""
import httpx
import pytest
import pytest_asyncio

from app.core import jwt_keys, redis_client
from app.db import engine
from app.main import app

BASE = "http://testserver"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


def _admin_headers(admin):
    token = jwt_keys.encode({"sub": admin.id, "type": "access", "role": admin.role})
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_admin_readonly_endpoints_do_not_500(seed_users):
    admin, _normal = seed_users
    headers = _admin_headers(admin)
    paths = [
        "/api/v1/health",
        "/api/v1/ops/metrics",
        "/api/v1/agents",
        "/api/v1/skills",
        "/api/v1/skills/triggers",
        "/api/v1/roles",
        "/api/v1/users",
        "/api/v1/projects",
        "/api/v1/intents",
        "/api/v1/tasks",
        "/api/v1/audit-logs",
        "/api/v1/audit-logs/chain/verify",
        "/api/v1/admin/permissions",
        "/api/v1/admin/path-rules",
        "/api/v1/admin/race-conflicts",
        "/api/v1/admin/storage/trash",
        "/api/v1/messages",
        "/api/v1/messages/groups",
        "/api/v1/knowledge/stats",
        "/api/v1/knowledge/documents",
        "/api/v1/knowledge/articles",
        "/api/v1/knowledge/ontology",
        "/api/v1/system/status",
    ]
    failures = []
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        for path in paths:
            resp = await client.get(path, headers=headers)
            if resp.status_code >= 500:
                failures.append((path, resp.status_code, resp.text[:200]))
    assert not failures, failures


@pytest.mark.asyncio
async def test_public_health_and_auth_required(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        health = await client.get("/api/v1/health")
        assert health.status_code == 200
        assert "status" in health.json()

        unauthorized = await client.get("/api/v1/agents")
        assert unauthorized.status_code in (401, 403)


@pytest.mark.asyncio
async def test_login_and_session_endpoints(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
        )
        assert login.status_code == 200, login.text
        assert "iacp_access_token" in login.headers.get("set-cookie", "")

        mfa = await client.get("/api/v1/auth/mfa/status")
        assert mfa.status_code == 200, mfa.text

        codes = await client.get("/api/v1/auth/recovery-codes/status")
        assert codes.status_code == 200, codes.text

        logout = await client.post("/api/v1/auth/logout")
        assert logout.status_code < 500, logout.text
