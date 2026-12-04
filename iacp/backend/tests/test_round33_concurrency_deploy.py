"""第 33 轮：并发压测与部署层审计发现的问题。

核心 bug：管理员删除后 system_config 里残留 bootstrap_admin 占位行，
但 register() 在占位行主键冲突时无条件把新用户降级成普通用户 ——
系统从此永远没有管理员：所有注册要么 403（无令牌）要么静默降级（带令牌）。
修复：占位行指向的用户已不是活跃管理员时，用条件 UPDATE 原子接管。
同时把"管理员存在"的判定收紧为 role=admin 且 status=active。
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.base import Base


@pytest_asyncio.fixture
async def auth_db(tmp_path):
    db_path = tmp_path / "auth_r33.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool, future=True
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    yield session_maker
    await engine.dispose()


@pytest.fixture
def with_bootstrap_token(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "bootstrap_admin_token", "tok-abc123")
    # 注册限流按 client_id 计数，测试里大量注册会互相触发 429
    async def no_limit(client_id):
        return None

    monkeypatch.setattr(auth_service_rate_limit_target, "_check_register_rate_limit", no_limit)


# register() 内部直接引用了 _check_register_rate_limit，必须打在定义处
auth_service_rate_limit_target = __import__(
    "app.services.auth_service", fromlist=["_check_register_rate_limit"]
)


def _placeholder_value(session) -> str | None:
    return session.execute_sync_fn  # pragma: no cover - 占位防误用


@pytest.mark.asyncio
async def test_stale_placeholder_does_not_silently_demote(auth_db, with_bootstrap_token, caplog):
    """管理员已删除 + 占位行残留：带令牌注册必须接管成管理员，而不是静默降级。"""
    from app.models.config import SystemConfig
    from app.services import auth_service

    async with auth_db() as s:
        # 模拟历史状态：旧管理员被删除，占位行残留
        s.add(SystemConfig(key="bootstrap_admin", value="deleted-admin"))
        await s.commit()

        user = await auth_service.register(
            s, "new-admin", "Pw#123456", "admin",
            bootstrap_token="tok-abc123",
        )
        assert user["user"].role == "admin"
        row = (await s.execute(
            select(SystemConfig.value).where(SystemConfig.key == "bootstrap_admin")
        )).scalar_one()
        assert row == "new-admin"


@pytest.mark.asyncio
async def test_active_admin_placeholder_still_guards_race(auth_db, with_bootstrap_token):
    """占位行指向的用户仍是活跃管理员：并发第二个注册降级为普通用户。"""
    from app.models.config import SystemConfig
    from app.services import auth_service

    async with auth_db() as s:
        first = await auth_service.register(
            s, "admin1", "Pw#123456", "a1", bootstrap_token="tok-abc123"
        )
        assert first["user"].role == "admin"

        second = await auth_service.register(
            s, "admin2", "Pw#123456", "a2", bootstrap_token="tok-abc123"
        )
        assert second["user"].role == "user"
        # 占位行不被接管
        row = (await s.execute(
            select(SystemConfig.value).where(SystemConfig.key == "bootstrap_admin")
        )).scalar_one()
        assert row == "admin1"


@pytest.mark.asyncio
async def test_deleted_admin_registration_without_token_is_rejected(auth_db, with_bootstrap_token):
    """管理员已删除：无令牌注册仍 403，不能因为"没有管理员"就放开注册。"""
    from app.models.config import SystemConfig
    from app.services import auth_service

    async with auth_db() as s:
        s.add(SystemConfig(key="bootstrap_admin", value="deleted-admin"))
        await s.commit()
        with pytest.raises(HTTPException) as exc:
            await auth_service.register(s, "anyone", "Pw#123456", "x")
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_disabled_admin_no_longer_blocks_escalation(auth_db, with_bootstrap_token):
    """唯一管理员被禁用（数据修复场景）：带令牌的新注册应能接管管理员。

    注意：正常路径禁用管理员被 user_service 拦截（不能禁用管理员），这里
    直接造数据模拟"管理员被以其它方式失效"的库状态。
    """
    from app.models.user import User
    from app.services import auth_service

    async with auth_db() as s:
        dead = await auth_service.register(
            s, "old-admin", "Pw#123456", "old", bootstrap_token="tok-abc123"
        )
        assert dead["user"].role == "admin"
        # register 返回的 user 是 Pydantic 拷贝，必须改库里的行
        row = (await s.execute(
            select(User).where(User.username == "old-admin")
        )).scalar_one()
        row.status = "disabled"
        await s.commit()

    async with auth_db() as s:
        fresh = await auth_service.register(
            s, "new-admin", "Pw#123456", "new", bootstrap_token="tok-abc123"
        )
        assert fresh["user"].role == "admin"


@pytest.mark.asyncio
async def test_concurrent_register_produces_exactly_one_admin(auth_db, with_bootstrap_token):
    """并发注册竞态：恰好一个管理员，占位行与最终管理员一致。

    每个 register 调用用独立 session（同一 AsyncSession 不能被并发使用，
    这也正是多 worker / 并发请求下的真实形态）。
    """
    from app.models.config import SystemConfig
    from app.models.user import User
    from app.services import auth_service

    async def do_register(i: int):
        async with auth_db() as s:
            result = await auth_service.register(
                s, f"race-{i}", "Pw#123456", "r", bootstrap_token="tok-abc123"
            )
            return result["user"].role

    roles = sorted(await asyncio.gather(*[do_register(i) for i in range(4)]))
    assert roles.count("admin") == 1, roles
    async with auth_db() as s:
        admins = (await s.execute(
            select(User).where(User.role == "admin")
        )).scalars().all()
        assert len(admins) == 1
        row = (await s.execute(
            select(SystemConfig.value).where(SystemConfig.key == "bootstrap_admin")
        )).scalar_one()
        assert row == admins[0].username


def test_client_ip_behind_proxy(monkeypatch):
    """仅声明可信代理后才信任转发头，直连时忽略客户端伪造的 IP。"""
    from app.api.v1 import auth as auth_module
    from app.api.v1.auth import _client_ip

    class FakeRequest:
        def __init__(self, headers, host="10.0.0.1"):
            self.headers = headers
            self.client = type("C", (), {"host": host})()

    # 未声明可信代理（后端被直连）：一律用 TCP 对端地址，忽略转发头
    monkeypatch.setattr(auth_module.settings, "trust_proxy_headers", False)
    assert _client_ip(FakeRequest({"x-real-ip": "1.2.3.4"})) == "10.0.0.1"
    assert (
        _client_ip(FakeRequest({"x-forwarded-for": "6.6.6.6, 10.0.0.9"}))
        == "10.0.0.1"
    )

    # 可信代理后：X-Real-IP 优先，XFF 取最后一跳（不受最左侧伪造头影响）
    monkeypatch.setattr(auth_module.settings, "trust_proxy_headers", True)
    assert _client_ip(FakeRequest({})) == "10.0.0.1"
    assert _client_ip(FakeRequest({"x-real-ip": "1.2.3.4"})) == "1.2.3.4"
    assert (
        _client_ip(FakeRequest({"x-forwarded-for": "6.6.6.6, 10.0.0.9"}))
        == "10.0.0.9"
    )
    # 空头回退
    assert _client_ip(FakeRequest({"x-forwarded-for": "  "})) == "10.0.0.1"
