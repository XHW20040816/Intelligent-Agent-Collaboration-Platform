"""覆盖率补充：认证错误分支 + Agent 接口参数 / 404 / 422 主路径。

目标是为 ``app/services/auth_service.py``、``app/api/v1/auth.py`` 与
``app/api/v1/agents.py`` 中的低覆盖主路径补充真实 HTTP 断言：

- 登录失败（错误密码 / 未知用户）返回 401；
- 无 Cookie 时 refresh 被拒、logout 仍可完成；
- 改密时旧密码错误 / 新密码与原密码相同 / 新密码过弱；
- 未启用 MFA 时的 setup 与 disable 分支；
- 恢复码重新生成与剩余数量查询；
- Agent 列表过滤参数、不存在 ID 的 404、缺字段 422，
  以及已存在 Agent 的审批 / 心跳 / 详情分支。

登录类用例统一清理 Redis 中的登录失败计数、账号计数与 IP 封禁键，
避免跨用例累加触发验证码挑战或限流（不对具体次数做脆弱假设）。
"""
import uuid

import httpx
import pytest
import pytest_asyncio

from app.core import redis_client
from app.db import async_session, engine
from app.main import app

BASE = "http://testserver"


async def _purge_login_state() -> None:
    """清空登录失败计数与 IP 封禁键，保证每个用例从零风险开始。"""
    try:
        from app.core.redis_client import get_redis

        r = await get_redis()
        for pattern in ("ratelimit:login*", "ipban:*", "totp:used:*"):
            keys = [key async for key in r.scan_iter(match=pattern)]
            if keys:
                await r.delete(*keys)
    except Exception:
        # Redis 不可用时业务侧有单进程兜底，清理失败不应让用例中断
        pass


@pytest_asyncio.fixture(autouse=True)
async def _isolate_redis_and_engine():
    """重置 Redis 连接池与登录风险状态，用例结束后释放数据库引擎。"""
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    await _purge_login_state()
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


def _device_headers() -> dict:
    """每个用例独立设备指纹。

    device_trust 表会长期保留，若多个用例共用同一设备号，失败次数会在
    多次运行间累计并拉低信誉分，最终把登录推向验证码挑战。这里按用例生成
    随机 X-Device-Id，等价于"新设备"，只消耗本用例内的失败计数。
    """
    return {"X-Device-Id": f"cov-auth-{uuid.uuid4().hex}"}


async def _login(
    client: httpx.AsyncClient,
    username: str = "admin",
    password: str = "Admin@12345",
) -> httpx.Response:
    return await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )


async def _login_ok(client: httpx.AsyncClient) -> httpx.Response:
    resp = await _login(client)
    assert resp.status_code == 200, resp.text
    return resp


async def _reset_admin_mfa(user_id: str) -> None:
    """把测试账号的 MFA 状态复位，保证 setup 用例在重复运行时行为一致。"""
    from sqlalchemy import update

    from app.models.user import User

    async with async_session() as db:
        await db.execute(
            update(User)
            .where(User.id == user_id)
            .values(mfa_secret=None, mfa_enabled=False)
        )
        await db.commit()


# ─── 登录失败分支 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_login_wrong_password_returns_401(seed_users):
    """已存在用户但密码错误：统一返回 401，不泄露账号是否存在。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await _login(client, password="WrongPassword@999")
        assert resp.status_code == 401, resp.text
        assert "用户名或密码错误" in resp.text


@pytest.mark.asyncio
async def test_login_unknown_user_returns_401(seed_users):
    """不存在的用户名：走恒定时间假哈希校验，同样返回 401。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        username = f"ghost_{uuid.uuid4().hex[:10]}"
        resp = await _login(client, username=username, password="Whatever@123")
        assert resp.status_code == 401, resp.text
        assert "用户名或密码错误" in resp.text


@pytest.mark.asyncio
async def test_login_weak_payload_rejected_by_schema(seed_users):
    """密码超过 72 字节被入口 schema 拦下，返回 422 而不是 500。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "a" * 80},
            headers=_device_headers(),
        )
        assert resp.status_code == 422, resp.text


# ─── 刷新 / 注销无 Cookie 分支 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_without_any_token_returns_401(seed_users):
    """既无请求体 token 也无 Cookie：在路由层直接 401。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post("/api/v1/auth/refresh", json={"refresh_token": ""})
        assert resp.status_code == 401, resp.text
        assert "缺少 refresh_token" in resp.text

        # 完全不传请求体同样命中缺 token 分支
        resp_no_body = await anon.post("/api/v1/auth/refresh")
        assert resp_no_body.status_code == 401, resp_no_body.text


@pytest.mark.asyncio
async def test_refresh_with_invalid_token_returns_401(seed_users):
    """请求体携带非法 refresh_token：服务层解码失败统一 401。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post(
            "/api/v1/auth/refresh", json={"refresh_token": "not-a-valid-jwt"}
        )
        assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_logout_without_cookie_returns_200(seed_users):
    """无 Cookie 注销：没有 token 可撤销，但仍应清理 Cookie 并返回成功。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post("/api/v1/auth/logout", json={})
        assert resp.status_code == 200, resp.text
        assert resp.json()["detail"] == "已注销"
        joined = "\n".join(resp.headers.get_list("set-cookie")).lower()
        assert "max-age=0" in joined

        # 不带请求体也应走通同一分支
        resp_no_body = await anon.post("/api/v1/auth/logout")
        assert resp_no_body.status_code == 200, resp_no_body.text


# ─── 修改密码分支 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_change_password_wrong_current_returns_400(seed_users):
    """旧密码错误：400，且不修改密码。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.post(
            "/api/v1/auth/change-password",
            json={
                "current_password": "WrongCurrent@1",
                "new_password": "NewStrong@123",
            },
        )
        assert resp.status_code == 400, resp.text
        assert "当前密码错误" in resp.text


@pytest.mark.asyncio
async def test_change_password_same_as_current_returns_400(seed_users):
    """新旧密码相同：在通过旧密码校验后再拒绝，返回 400。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.post(
            "/api/v1/auth/change-password",
            json={
                "current_password": "Admin@12345",
                "new_password": "Admin@12345",
            },
        )
        assert resp.status_code == 400, resp.text
        assert "新密码不能与当前密码相同" in resp.text


@pytest.mark.asyncio
async def test_change_password_weak_new_returns_422(seed_users):
    """新密码不含数字：入口 schema 的强度校验直接 422。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.post(
            "/api/v1/auth/change-password",
            json={
                "current_password": "Admin@12345",
                "new_password": "abcdefgh",
            },
        )
        assert resp.status_code == 422, resp.text


# ─── MFA 未启用分支 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mfa_setup_then_disable_when_not_enabled(seed_users):
    """未启用状态：setup 生成密钥，disable 因未启用返回 400。"""
    admin, _normal = seed_users
    await _reset_admin_mfa(admin.id)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            await _login_ok(client)

            setup = await client.post("/api/v1/auth/mfa/setup")
            assert setup.status_code == 200, setup.text
            body = setup.json()
            assert body["secret"]
            assert body["otpauth_uri"].startswith("otpauth://totp/")
            assert body["digits"] == 6
            assert body["period"] == 30

            # 此时仍是"未启用"：disable 走未启用分支
            disable = await client.post(
                "/api/v1/auth/mfa/disable", json={"code": "123456"}
            )
            assert disable.status_code == 400, disable.text
            assert "两步验证未启用" in disable.text
    finally:
        await _reset_admin_mfa(admin.id)


# ─── 恢复码分支 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_recovery_codes_regenerate_and_status(seed_users):
    """生成恢复码返回 8 个明文码；重新生成会作废旧码，剩余数量仍为 8。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)

        first = await client.post("/api/v1/auth/recovery-codes")
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["count"] == 8
        assert len(first_body["codes"]) == 8

        status = await client.get("/api/v1/auth/recovery-codes/status")
        assert status.status_code == 200, status.text
        assert status.json()["remaining"] == 8

        # 重新生成：删除未使用旧码后写入新批次，剩余数量保持一致
        second = await client.post("/api/v1/auth/recovery-codes")
        assert second.status_code == 200, second.text
        assert second.json()["count"] == 8

        status_again = await client.get("/api/v1/auth/recovery-codes/status")
        assert status_again.status_code == 200, status_again.text
        assert status_again.json()["remaining"] == 8


# ─── Agent 列表 / 详情 / 自服务分支 ──────────────────────────────────


@pytest.mark.asyncio
async def test_list_agents_accepts_filter_query_params(seed_users):
    """列表接口对 type/status 等查询参数保持兼容，返回 200 与数组。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.get(
            "/api/v1/agents",
            params={"type": "code", "status": "online", "page": 1, "page_size": 10},
        )
        assert resp.status_code == 200, resp.text
        assert isinstance(resp.json(), list)


@pytest.mark.asyncio
async def test_get_unknown_agent_returns_404(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.get(f"/api/v1/agents/no-such-{uuid.uuid4().hex}")
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "Agent not found"


@pytest.mark.asyncio
async def test_heartbeat_unknown_agent_returns_404(seed_users):
    """心跳属匿名自服务路径：先查记录，不存在直接 404。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        resp = await anon.post(
            f"/api/v1/agents/no-such-{uuid.uuid4().hex}/heartbeat", json={}
        )
        assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_approve_unknown_agent_returns_404(seed_users):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        await _login_ok(client)
        resp = await client.post(f"/api/v1/agents/no-such-{uuid.uuid4().hex}/approve")
        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "Agent not found"


@pytest.mark.asyncio
async def test_register_agent_missing_fields_returns_422(seed_users):
    """缺 type 字段 / 名称全空白：请求体校验失败返回 422，不创建记录。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        missing_type = await anon.post("/api/v1/agents", json={"name": "only-name"})
        assert missing_type.status_code == 422, missing_type.text

        blank_name = await anon.post(
            "/api/v1/agents", json={"name": "   ", "type": "code"}
        )
        assert blank_name.status_code == 422, blank_name.text


@pytest.mark.asyncio
async def test_existing_agent_approve_heartbeat_and_detail(seed_users):
    """直接落一条 Agent：审批缺端点 400、管理员心跳 403、详情可读。"""
    from sqlalchemy import delete

    from app.models.agent import Agent

    suffix = uuid.uuid4().hex[:8]
    agent_id = ""
    async with async_session() as db:
        agent = Agent(
            name=f"cov-agent-{suffix}",
            type="code",
            model="",
            api_format="openai_chat",
            api_key_hash="",
            api_key_prefix="",
            base_url="",
            capabilities=[],
            description="覆盖率测试临时智能体",
            endpoint="",
            status="pending",
            last_heartbeat=None,
            auth_token_enc="",
        )
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        agent_id = agent.id

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            await _login_ok(client)

            # 未上报端点，管理员审批被拒
            approve = await client.post(f"/api/v1/agents/{agent_id}/approve")
            assert approve.status_code == 400, approve.text
            assert "尚未上报端点" in approve.text

            # 管理员持会话调心跳：不允许代替 Agent 续命
            heartbeat = await client.post(
                f"/api/v1/agents/{agent_id}/heartbeat", json={}
            )
            assert heartbeat.status_code == 403, heartbeat.text
            assert "heartbeat 只能由 Agent 自身上报" in heartbeat.text

            detail = await client.get(f"/api/v1/agents/{agent_id}")
            assert detail.status_code == 200, detail.text
            body = detail.json()
            assert body["id"] == agent_id
            # 从未上报心跳，按离线处理
            assert body["status"] == "offline"
    finally:
        async with async_session() as db:
            await db.execute(delete(Agent).where(Agent.id == agent_id))
            await db.commit()


# ─── Agent 请求校验与序列化助手（纯函数/分支） ──────────────────────


def test_is_internal_host_classification():
    """内网判定：回环/私网/链路本地放行，公网 IP 拒绝，服务名放行。"""
    from app.api.v1.agents import _is_internal_host

    assert _is_internal_host("") is True
    assert _is_internal_host("localhost") is True
    assert _is_internal_host("testclient") is True
    assert _is_internal_host("10.1.2.3") is True
    assert _is_internal_host("127.0.0.1") is True
    assert _is_internal_host("169.254.1.1") is True
    # 去掉 IPv6 方括号后按回环处理
    assert _is_internal_host("[::1]") is True
    # 无点号主机名视为容器服务名
    assert _is_internal_host("agent-code") is True
    assert _is_internal_host("8.8.8.8") is False


def test_request_is_internal_checks_socket_and_proxy_headers(monkeypatch):
    """同时校验 socket 对端与代理头，任一侧为公网即判定非内网。"""
    from types import SimpleNamespace

    from app.api.v1 import agents as agents_api
    from app.config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    public_socket = SimpleNamespace(client=SimpleNamespace(host="8.8.8.8"), headers={})
    assert agents_api._request_is_internal(public_socket) is False
    private_socket = SimpleNamespace(client=SimpleNamespace(host="10.0.0.5"), headers={})
    assert agents_api._request_is_internal(private_socket) is True

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    real_ip_public = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.5"),
        headers={"x-real-ip": "8.8.8.8"},
    )
    assert agents_api._request_is_internal(real_ip_public) is False
    # X-Forwarded-For 取最后一跳：最左侧可被客户端伪造
    forwarded_private = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.5"),
        headers={"x-forwarded-for": "8.8.8.8, 192.168.1.9"},
    )
    assert agents_api._request_is_internal(forwarded_private) is True
    forwarded_public = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.5"),
        headers={"x-forwarded-for": "192.168.1.9, 8.8.8.8"},
    )
    assert agents_api._request_is_internal(forwarded_public) is False
    # 无 client 信息时不因 socket 侧判定失败
    no_client = SimpleNamespace(client=None, headers={})
    assert agents_api._request_is_internal(no_client) is True


def test_validate_agent_endpoint_allows_internal_and_blocks_public(monkeypatch):
    """Agent 端点只允许内网/回环/无点号服务名，公网与非法协议 400。"""
    from fastapi import HTTPException

    from app.api.v1.agents import _validate_agent_endpoint
    from app.config import settings

    _validate_agent_endpoint("")
    _validate_agent_endpoint("http://localhost:8001")
    _validate_agent_endpoint("http://127.0.0.1:8001")
    _validate_agent_endpoint("http://10.0.0.8:8001")
    _validate_agent_endpoint("http://agent-code:8001")

    monkeypatch.setattr(settings, "agent_allowed_endpoint_hosts", "agents.example.com")
    _validate_agent_endpoint("https://agents.example.com/hook")

    for bad in (
        "ftp://10.0.0.1/x",
        "http://8.8.8.8:8001",
        "http://evil.example.com",
        "http:///no-host",
        "http://169.254.169.254/latest/meta-data",
    ):
        with pytest.raises(HTTPException) as exc:
            _validate_agent_endpoint(bad)
        assert exc.value.status_code == 400


def test_validate_llm_base_url_blocks_metadata_and_special_addresses():
    """模型 base_url 允许公网厂商，仅拦截非法协议与危险地址。"""
    from fastapi import HTTPException

    from app.api.v1.agents import _validate_llm_base_url

    _validate_llm_base_url("")
    _validate_llm_base_url("https://api.deepseek.com")
    _validate_llm_base_url("http://127.0.0.1:11434")

    for bad in (
        "ftp://api.example.com",
        "http://metadata.google.internal/computeMetadata",
        "http://169.254.169.254/latest",
        "http://0.0.0.0:8000",
        "http://224.0.0.1",
        "http:///no-host",
    ):
        with pytest.raises(HTTPException) as exc:
            _validate_llm_base_url(bad)
        assert exc.value.status_code == 400


def test_trusted_agent_names_reads_agents_json():
    """内置拓扑名单来自仓库根目录 agents.json。"""
    from app.api.v1.agents import _trusted_agent_names

    names = _trusted_agent_names()
    assert "CodeAgent-01" in names
    assert "PlanAgent-01" in names


def test_ensure_agent_access_admin_owner_and_null_owner():
    """普通用户仅能访问自己的 Agent，无归属与越权统一 404。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.v1.agents import _ensure_agent_access
    from app.models.agent import Agent

    agent = Agent(name="cov-access", type="code", endpoint="", owner_id="user-1")
    admin = SimpleNamespace(
        state=SimpleNamespace(user={"id": "admin-1", "role": "admin"})
    )
    _ensure_agent_access(agent, admin)

    owner = SimpleNamespace(state=SimpleNamespace(user={"id": "user-1", "role": "user"}))
    _ensure_agent_access(agent, owner)

    other = SimpleNamespace(state=SimpleNamespace(user={"id": "user-2", "role": "user"}))
    with pytest.raises(HTTPException) as exc:
        _ensure_agent_access(agent, other)
    assert exc.value.status_code == 404

    no_owner = Agent(name="cov-global", type="code", endpoint="", owner_id=None)
    with pytest.raises(HTTPException):
        _ensure_agent_access(no_owner, owner)


def test_verify_agent_self_service_admin_shared_and_dedicated(monkeypatch):
    """自服务令牌校验：管理员放行、共享令牌用于首次注册、专属令牌优先。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.v1 import agents as agents_api
    from app.config import settings
    from app.models.agent import Agent
    from app.schemas.agent import encrypt_api_key

    admin = SimpleNamespace(
        state=SimpleNamespace(user={"id": "a", "role": "admin"}), headers={}
    )
    assert agents_api._verify_agent_self_service(admin) is True

    anon = SimpleNamespace(state=SimpleNamespace(), headers={})
    monkeypatch.setattr(settings, "agent_token", "")
    with pytest.raises(HTTPException) as exc:
        agents_api._verify_agent_self_service(anon)
    assert exc.value.status_code == 401

    monkeypatch.setattr(settings, "agent_token", "shared-token")
    wrong = SimpleNamespace(state=SimpleNamespace(), headers={"X-Agent-Token": "bad"})
    with pytest.raises(HTTPException):
        agents_api._verify_agent_self_service(wrong)
    right = SimpleNamespace(
        state=SimpleNamespace(), headers={"X-Agent-Token": "shared-token"}
    )
    assert agents_api._verify_agent_self_service(right) is False

    encrypted, _prefix = encrypt_api_key("dedicated-token")
    agent = Agent(name="cov-token", type="code", endpoint="", auth_token_enc=encrypted)
    dedicated_ok = SimpleNamespace(
        state=SimpleNamespace(), headers={"X-Agent-Token": "dedicated-token"}
    )
    assert agents_api._verify_agent_self_service(dedicated_ok, agent) is False
    dedicated_bad = SimpleNamespace(
        state=SimpleNamespace(), headers={"X-Agent-Token": "nope"}
    )
    with pytest.raises(HTTPException) as exc2:
        agents_api._verify_agent_self_service(dedicated_bad, agent)
    assert exc2.value.status_code == 401

    # 专属令牌密文损坏：解密失败按无令牌处理并拒绝
    broken = Agent(name="cov-broken", type="code", endpoint="", auth_token_enc="broken")
    with pytest.raises(HTTPException) as exc3:
        agents_api._verify_agent_self_service(dedicated_ok, broken)
    assert exc3.value.status_code == 401


def test_to_response_masks_keys_and_hides_internal_fields():
    """序列化：非管理员不下发内部地址/密钥/心跳，两种密钥遮蔽分支都可用。"""
    from datetime import datetime

    from app.api.v1.agents import _to_response
    from app.models.agent import Agent

    agent = Agent(
        name="cov-mask",
        type="code",
        model="demo-model",
        api_format="openai_chat",
        api_key_hash="encrypted-value",
        api_key_prefix="abcd",
        base_url="http://10.0.0.1",
        capabilities=[{"name": "code"}],
        description="描述",
        status="online",
        endpoint="http://127.0.0.1:8001",
        last_heartbeat=datetime(2025, 1, 1, 0, 0, 0),
    )
    agent.id = "cov-mask-id"
    agent.created_at = datetime(2025, 1, 1, 0, 0, 0)

    full = _to_response(agent, include_internal=True)
    assert full["id"] == "cov-mask-id"
    assert full["api_key_masked"] == "****abcd"
    assert full["endpoint"] == "http://127.0.0.1:8001"
    assert full["last_heartbeat"]

    hidden = _to_response(agent, include_internal=False)
    assert hidden["base_url"] == ""
    assert hidden["api_key_masked"] == ""
    assert hidden["last_heartbeat"] is None

    # 旧版 sha256 哈希值走 mask_api_key 分支
    agent.api_key_hash = "sha256:salt:digest"
    legacy = _to_response(agent)
    assert legacy["api_key_masked"]


# ─── 认证请求上下文助手（IP / 设备指纹） ─────────────────────────────


def test_client_ip_trust_proxy_and_fallback(monkeypatch):
    """信任代理时优先 X-Real-IP，其次取 X-Forwarded-For 最后一跳。"""
    from types import SimpleNamespace

    from app.api.v1 import auth as auth_api
    from app.config import settings

    auth_api._warned_proxy_header_ignored = False
    monkeypatch.setattr(settings, "trust_proxy_headers", True)

    real_ip = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-real-ip": "8.8.8.8"},
    )
    assert auth_api._client_ip(real_ip) == "8.8.8.8"

    forwarded = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-forwarded-for": "1.1.1.1, 2.2.2.2"},
    )
    assert auth_api._client_ip(forwarded) == "2.2.2.2"

    direct = SimpleNamespace(client=SimpleNamespace(host="10.0.0.9"), headers={})
    assert auth_api._client_ip(direct) == "10.0.0.9"

    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    untrusted = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.2"),
        headers={"x-forwarded-for": "8.8.8.8"},
    )
    assert auth_api._client_ip(untrusted) == "10.0.0.2"
    # 只告警一次，避免每条请求刷日志
    assert auth_api._warned_proxy_header_ignored is True

    no_client = SimpleNamespace(client=None, headers={})
    assert auth_api._client_ip(no_client) == "unknown"


@pytest.mark.asyncio
async def test_normal_user_can_register_private_agent(seed_users):
    """普通用户可经 /agents/mine 自建私有智能体，并只在自己的列表可见。"""
    _admin, normal = seed_users
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        login = await _login(client, username="demo_user", password="Demo@12345")
        assert login.status_code == 200, login.text

        name = f"MyAgent-{uuid.uuid4().hex[:8]}"
        created = await client.post(
            "/api/v1/agents/mine",
            json={
                "name": name,
                "type": "code",
                "model": "gpt-4o-mini",
                "api_format": "openai_chat",
                "base_url": "",
                "api_key": "sk-test-private",
                "description": "我的私有智能体",
            },
        )
        assert created.status_code == 201, created.text
        agent_id = created.json()["id"]

        listed = await client.get("/api/v1/agents")
        assert listed.status_code == 200, listed.text
        rows = listed.json()
        assert any(row["id"] == agent_id and row["name"] == name for row in rows)

        deleted = await client.delete(f"/api/v1/agents/{agent_id}")
        assert deleted.status_code in (200, 204), deleted.text


def test_device_id_prefers_header_then_ua_hash(monkeypatch):
    """设备指纹：优先 X-Device-Id，否则 UA+IP 短哈希，完全缺失返回空串。"""
    from types import SimpleNamespace

    from app.api.v1 import auth as auth_api
    from app.config import settings

    monkeypatch.setattr(settings, "trust_proxy_headers", False)

    with_header = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-device-id": "device-abc", "user-agent": "ua"},
    )
    assert auth_api._device_id(with_header) == "device-abc"

    hashed = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"user-agent": "ua"},
    )
    hashed_value = auth_api._device_id(hashed)
    assert len(hashed_value) == 32
    assert hashed_value.isalnum()

    no_ua = SimpleNamespace(client=SimpleNamespace(host="10.0.0.1"), headers={})
    assert auth_api._device_id(no_ua) == ""


# ─── 认证服务助手与错误分支（直接调用服务层） ────────────────────────


def test_password_helpers_guard_length_and_bad_hash():
    """密码校验：普通错误返回 False；超长与非 bcrypt 哈希都不应抛异常。"""
    from app.services import auth_service

    hashed = auth_service._hash_password("GoodPass123")
    assert auth_service._verify_password("GoodPass123", hashed) is True
    assert auth_service._verify_password("bad", hashed) is False
    assert auth_service._verify_password("a" * 73, hashed) is False
    assert auth_service._verify_password("GoodPass123", "not-a-bcrypt-hash") is False
    assert auth_service._hash_refresh_token("token") == auth_service._hash_refresh_token(
        "token"
    )


def test_expiry_and_seconds_since_handle_naive_aware():
    """过期判定与时间差同时兼容 naive（按 UTC）与 aware 时间。"""
    from datetime import datetime, timedelta, timezone

    from app.services import auth_service

    now = datetime.now(timezone.utc)
    assert auth_service._is_expired(now - timedelta(seconds=5)) is True
    assert auth_service._is_expired(now + timedelta(seconds=60)) is False
    naive_past = (now - timedelta(seconds=5)).replace(tzinfo=None)
    assert auth_service._is_expired(naive_past) is True

    assert auth_service._seconds_since(None) is None
    assert auth_service._seconds_since(now - timedelta(seconds=5)) >= 4
    assert auth_service._seconds_since(naive_past) >= 4


@pytest.mark.asyncio
async def test_failure_count_backend_unavailable_returns_503(monkeypatch):
    """限流后端不可用时 fail-closed：抛 503 而不是放行。"""
    from fastapi import HTTPException

    from app.core import redis_client
    from app.services import auth_service

    async def _boom(*args, **kwargs):
        raise redis_client.RateLimitBackendUnavailable("down")

    monkeypatch.setattr(auth_service, "rate_limit_count", _boom)
    with pytest.raises(HTTPException) as exc:
        await auth_service._failure_count("login:test", 300)
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_auth_service_missing_user_branches(seed_users):
    """不存在的用户 ID：改密/重置/状态/setup 均返回 404。"""
    from fastapi import HTTPException

    from app.services import auth_service

    missing = f"missing-{uuid.uuid4().hex}"
    async with async_session() as db:
        for call in (
            auth_service.change_password(db, missing, "Old@12345", "New@12345"),
            auth_service.reset_password(db, missing),
            auth_service.mfa_status(db, missing),
            auth_service.mfa_setup(db, missing),
        ):
            with pytest.raises(HTTPException) as exc:
                await call
            assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_auth_service_mfa_enable_branches(seed_users):
    """未生成密钥时 enable 400；错误动态码 400；已启用时再次 setup 409。"""
    from fastapi import HTTPException
    from sqlalchemy import update

    from app.models.user import User
    from app.services import auth_service

    admin, _normal = seed_users
    await _reset_admin_mfa(admin.id)
    try:
        async with async_session() as db:
            with pytest.raises(HTTPException) as exc:
                await auth_service.mfa_enable(db, admin.id, "123456")
            assert exc.value.status_code == 400

            await auth_service.mfa_setup(db, admin.id)
            with pytest.raises(HTTPException) as exc2:
                await auth_service.mfa_enable(db, admin.id, "000000")
            assert exc2.value.status_code == 400

        async with async_session() as db:
            await db.execute(
                update(User).where(User.id == admin.id).values(mfa_enabled=True)
            )
            await db.commit()
            with pytest.raises(HTTPException) as exc3:
                await auth_service.mfa_setup(db, admin.id)
            assert exc3.value.status_code == 409
    finally:
        await _reset_admin_mfa(admin.id)


@pytest.mark.asyncio
async def test_refresh_service_type_and_unknown_token_branches(seed_users):
    """access token 冒充 refresh 与未落库 refresh token 都返回 401。"""
    from fastapi import HTTPException

    from app.core.jwt_utils import create_access_token, create_refresh_token
    from app.services import auth_service

    admin, _normal = seed_users
    async with async_session() as db:
        access = create_access_token(
            admin.id, admin.role, admin.username or "", getattr(admin, "token_version", 0) or 0
        )
        with pytest.raises(HTTPException) as exc:
            await auth_service.refresh(db, access)
        assert exc.value.status_code == 401

        orphan = create_refresh_token(admin.id)
        with pytest.raises(HTTPException) as exc2:
            await auth_service.refresh(db, orphan)
        assert exc2.value.status_code == 401

        # 注销一个不存在的 token 应为静默 no-op
        await auth_service.logout(db, "unknown-refresh-token")
