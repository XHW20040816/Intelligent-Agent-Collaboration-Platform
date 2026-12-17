"""知识库条目接口的分支覆盖。"""
from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio

from app.db import engine
from app.main import app

BASE = "http://testserver"


def _device_headers() -> dict:
    return {"X-Device-Id": f"covk-{uuid.uuid4().hex}"}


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
async def demo_client(seed_users):
    async with _make_client() as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client
    await engine.dispose()


@pytest.mark.asyncio
async def test_knowledge_article_list_and_missing(demo_client, seed_users):
    listed = await demo_client.get("/api/v1/knowledge/articles")
    assert listed.status_code == 200, listed.text
    assert "items" in listed.json() and listed.json()["total"] >= 0

    missing = uuid.uuid4().hex
    assert (
        await demo_client.get(f"/api/v1/knowledge/articles/{missing}")
    ).status_code == 404
    assert (
        await demo_client.delete(f"/api/v1/knowledge/articles/{missing}")
    ).status_code == 404
