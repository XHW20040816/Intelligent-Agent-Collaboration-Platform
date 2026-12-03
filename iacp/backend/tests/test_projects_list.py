"""项目列表分页回归：list_projects 必须真的做 offset/limit（曾因缺 offset 全量 500）。"""
import httpx
import pytest
import pytest_asyncio

from app.api.deps import engine
from app.core import jwt_keys, redis_client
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


@pytest.mark.asyncio
async def test_projects_list_second_page_returns_200(seed_users):
    admin, _normal = seed_users
    headers = {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": admin.id, "type": "access", "role": admin.role})
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        first = await client.get("/api/v1/projects?page=1&page_size=1", headers=headers)
        assert first.status_code == 200, first.text
        second = await client.get("/api/v1/projects?page=2&page_size=1", headers=headers)
        assert second.status_code == 200, second.text
        assert len(first.json()) == 1
