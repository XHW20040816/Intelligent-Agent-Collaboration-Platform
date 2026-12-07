"""Cookie 认证（localStorage 加固）— Set-Cookie 下发、Cookie 鉴权、刷新与注销。

浏览器主通道：登录成功后 token 经 HttpOnly Cookie 携带，前端不再保存明文；
Bearer 头保留给脚本/Agent/测试。本文件用真实 HTTP 登录链路验证两端契约。
"""
import httpx
import pytest
import pytest_asyncio

from app.core import redis_client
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


async def _login(client: httpx.AsyncClient) -> httpx.Response:
    return await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "Admin@12345"},
    )


@pytest.mark.asyncio
async def test_login_sets_httponly_cookies(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await _login(client)
        assert resp.status_code == 200, resp.text

        # 默认浏览器通道：响应体不含 token 明文（防 XSS 经 refresh 回取）
        body = resp.json()
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert body["user"]["username"] == "admin"

        joined = "\n".join(resp.headers.get_list("set-cookie"))
        assert "iacp_access_token=" in joined
        assert "iacp_refresh_token=" in joined
        assert "httponly" in joined.lower()
        assert "samesite=lax" in joined.lower()
        assert "path=/" in joined.lower()


@pytest.mark.asyncio
async def test_task_detail_cross_user_idor_blocked(seed_users):
    """任务数据已存在时的跨用户 IDOR 端到端验证。

    此前只核对了代码层 ``can_access_owned``，没有真实任务行做黑盒验证。
    这里直接落一条属于 demo_user 的任务，再用另一个普通账号登录读取：
    必须拿不到详情，而所有者本人可以拿到。
    """
    import asyncio
    import uuid

    from app.db import async_session
    from app.models.task import Task
    from app.models.user import User
    from app.services.auth_service import _hash_password

    suffix = uuid.uuid4().hex[:8]
    task_id = f"task-idor-e2e-{suffix}"
    username = f"idor_intruder_{suffix}"
    _admin, owner = seed_users
    async with async_session() as db:
        intruder = User(
            username=username,
            password_hash=await asyncio.to_thread(_hash_password, "Intruder@12345"),
            nickname="越权访问者",
            role="user",
            status="active",
        )
        db.add(intruder)
        db.add(
            Task(
                id=task_id,
                owner_id=owner.id,
                status="completed",
                runtime_profile="flash",
                engine_version="flash-dag-v1",
                execution_id=f"exec-idor-e2e-{suffix}",
                dag_definition={"nodes": [], "edges": []},
            )
        )
        await db.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": "Intruder@12345"},
        )
        assert login.status_code == 200, login.text
        forbidden = await client.get(f"/api/v1/tasks/{task_id}")
        assert forbidden.status_code in (403, 404), forbidden.text
        assert task_id not in forbidden.text

    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": "demo_user", "password": "Demo@12345"},
        )
        assert login.status_code == 200, login.text
        own = await client.get(f"/api/v1/tasks/{task_id}")
        assert own.status_code == 200, own.text
        assert own.json()["id"] == task_id


@pytest.mark.asyncio
async def test_bearer_compat_switch_returns_tokens_in_body(seed_users, monkeypatch):
    """AUTH_TOKENS_IN_BODY=true：脚本/CLI 显式开关，响应体回传 token 明文。"""
    from app.config import settings

    monkeypatch.setattr(settings, "auth_tokens_in_body", True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await _login(client)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["access_token"]
        assert body["refresh_token"]


@pytest.mark.asyncio
async def test_cookie_only_request_authenticated(seed_users):
    """不带 Authorization，仅凭 HttpOnly Cookie 访问需认证端点。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await _login(client)
        assert resp.status_code == 200, resp.text
        resp = await client.get("/api/v1/agents")
        assert resp.status_code == 200, resp.text

    # 无 Cookie 的匿名请求仍然 401
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.get("/api/v1/agents")
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_refresh_via_cookie_rotates(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        assert (await _login(client)).status_code == 200

        # 请求体留空，refresh token 由 Cookie 携带；轮换结果写回 Cookie，
        # 响应体默认不含 token 明文
        resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": ""})
        assert resp.status_code == 200, resp.text
        assert "access_token" not in resp.json()
        joined = "\n".join(resp.headers.get_list("set-cookie"))
        assert "iacp_access_token=" in joined
        assert "iacp_refresh_token=" in joined


@pytest.mark.asyncio
async def test_refresh_without_any_token_rejected(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post("/api/v1/auth/refresh", json={"refresh_token": ""})
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_logout_clears_cookies_and_revokes_refresh(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        login = await _login(client)
        assert login.status_code == 200, login.text
        # 响应体无 token 明文，从 Set-Cookie 取 refresh token 验证注销撤销
        refresh_token = login.cookies.get("iacp_refresh_token")
        assert refresh_token

        resp = await client.post("/api/v1/auth/logout", json={})
        assert resp.status_code == 200, resp.text
        joined = "\n".join(resp.headers.get_list("set-cookie"))
        assert "iacp_access_token=" in joined
        assert "iacp_refresh_token=" in joined
        assert "max-age=0" in joined.lower()

    # 注销后原 refresh token 已撤销：即便仍在请求体里也无法续期
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
        assert resp.status_code == 401


def test_ws_token_reads_cookie():
    from types import SimpleNamespace

    from app.api.v1.websocket import _ws_token

    ws = SimpleNamespace(headers={}, cookies={"iacp_access_token": "cookie-token"}, query_params={})
    assert _ws_token(ws) == ("cookie-token", False)


def test_ws_token_subprotocol_has_priority_over_cookie():
    from types import SimpleNamespace

    from app.api.v1.websocket import _ws_token

    ws = SimpleNamespace(
        headers={"sec-websocket-protocol": "iacp-auth, sub-token"},
        cookies={"iacp_access_token": "cookie-token"},
        query_params={},
    )
    assert _ws_token(ws) == ("sub-token", True)
