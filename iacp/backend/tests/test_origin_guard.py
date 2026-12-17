"""Origin/Referer 白名单校验（Cookie 认证的 CSRF 第二道防线）。

浏览器认证主通道是 HttpOnly Cookie，跨站写请求会自动携带；
SameSite=Lax 之外，再对带来源的写请求做白名单硬校验。
"""
import httpx
import pytest
import pytest_asyncio
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.core.origin_guard import allowed_origins, request_origin
from app.db import engine
from app.main import app

BASE = "http://testserver"
ALLOWED_ORIGIN = "http://localhost:5173"
EVIL_ORIGIN = "https://evil.example"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    yield
    await engine.dispose()


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


@pytest.mark.asyncio
async def test_unsafe_request_with_evil_origin_rejected(seed_users):
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
            headers={"Origin": EVIL_ORIGIN},
        )
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_unsafe_request_with_allowed_origin_passes(seed_users):
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
            headers={"Origin": ALLOWED_ORIGIN},
        )
        assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_unsafe_request_without_origin_passes(seed_users):
    """脚本/Agent/curl 不带 Origin/Referer，不受同源校验影响。"""
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
        )
        assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_evil_referer_falls_back_and_rejected(seed_users):
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
            headers={"Referer": f"{EVIL_ORIGIN}/login"},
        )
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_get_requests_not_affected_by_evil_origin():
    """同源校验只针对写方法；GET 即便来源异常也不拦截（读由 CORS 兜底）。"""
    async with _make_client() as client:
        resp = await client.get("/api/v1/health", headers={"Origin": EVIL_ORIGIN})
        assert resp.status_code == 200


def test_request_origin_referer_fallback():
    request = httpx.Request(
        "POST", "http://testserver/api/v1/x", headers={"Referer": "https://ok.example/page?x=1"}
    )
    assert request_origin(request) == "https://ok.example"


def test_allowed_origins_includes_host_fallback():
    allowed = allowed_origins("api.testserver:8000")
    assert "http://api.testserver:8000" in allowed
    assert "https://api.testserver:8000" in allowed
    assert settings.cors_origins.split(",")[0].strip() in allowed


def test_loopback_alias_accepted(monkeypatch):
    """CORS 里写 localhost、浏览器实际用 127.0.0.1 打开时不能判成跨站。

    CI 的 Playwright baseURL 是 127.0.0.1:5173，而默认 CORS_ORIGINS 只有
    localhost:5173；不归一会导致登录请求 403，进而全部 E2E 卡在登录页。
    """
    monkeypatch.setattr(settings, "cors_origins", "http://localhost:5173")
    monkeypatch.setattr(settings, "frontend_base_url", "")
    allowed = allowed_origins("127.0.0.1:8010")
    assert "http://127.0.0.1:5173" in allowed
    assert "http://localhost:5173" in allowed
    # 外部域名不被回环归一化顺带放宽
    assert "https://evil.example" not in allowed


@pytest.mark.asyncio
async def test_login_with_127_origin_passes(seed_users, monkeypatch):
    """回归：CI/Playwright 走 127.0.0.1:5173 时登录必须放行。"""
    monkeypatch.setattr(settings, "cors_origins", "http://localhost:5173")
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert resp.status_code == 200, resp.text


def test_ws_handshake_origin_whitelist(monkeypatch):
    """WS 握手带 Origin 时同样走白名单：跨站来源即便凭据有效也 1008 关闭。"""
    from starlette.testclient import TestClient

    from app.api.v1 import websocket as ws

    async def fake_user(token):
        return {"id": "u-1", "role": "user", "username": "tester"}

    async def empty_channel(channel):
        if False:  # 空异步生成器
            yield {}

    async def empty_snapshot(user):
        return []

    monkeypatch.setattr(ws, "_ws_user", fake_user)
    monkeypatch.setattr(ws, "subscribe_channel", empty_channel)
    monkeypatch.setattr(ws, "_ws_snapshot", empty_snapshot)

    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "/api/v1/ws", headers={"Origin": EVIL_ORIGIN}
    ):
        pass
    with client.websocket_connect(
        "/api/v1/ws", headers={"Origin": ALLOWED_ORIGIN}
    ) as sock:
        assert sock.receive_json()["type"] == "snapshot"
