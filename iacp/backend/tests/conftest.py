"""全局测试夹具。

单元测试不触发真实 Docker 调用（探测守护进程、构建镜像）：把容器隔离
固定为 off。容器行为本身由 test_round32 里打桩的用例覆盖。
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from app.config import settings


@pytest.fixture(autouse=True)
def _no_docker_in_tests(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "off")


@pytest.fixture(autouse=True)
def _reset_submit_quota():
    """清空真实 Redis 中的提交配额，避免重复跑全量时累计到 20 次上限。"""
    try:
        import redis

        client = redis.Redis.from_url(settings.redis_url, decode_responses=True, protocol=2)
        keys = list(client.scan_iter("ratelimit:sw:submit:*")) + list(client.scan_iter("submit:*"))
        if keys:
            client.delete(*keys)
        client.close()
    except Exception:
        # Redis 不可用时业务侧已有内存兜底，测试不因清理失败中断。
        pass
    yield


async def _ensure_seed_users() -> tuple[object, object]:
    """保证库里有 admin 与 demo_user 两个演示账号，返回 (admin, normal)。

    CI 的数据库是空库（alembic + seed_skills，不含用户），本地开发库则通常
    已有账号。依赖用户的测试统一走这里，保证两边行为一致。
    """
    from sqlalchemy import select

    from app.api.deps import async_session
    from app.models.user import User
    from app.services.auth_service import _hash_password
    async with async_session() as db:
        admin = (
            await db.execute(select(User).where(User.role == "admin").limit(1))
        ).scalars().first()
        normal = (
            await db.execute(
                select(User)
                .where(User.role != "admin", User.status == "active")
                .limit(1)
            )
        ).scalars().first()
        if admin is None:
            admin = User(
                username="admin",
                password_hash=await asyncio.to_thread(_hash_password, "Admin@12345"),
                nickname="系统管理员",
                role="admin",
                status="active",
            )
            db.add(admin)
        if normal is None:
            normal = User(
                username="demo_user",
                password_hash=await asyncio.to_thread(_hash_password, "Demo@12345"),
                nickname="演示用户",
                role="user",
                status="active",
            )
            db.add(normal)
        if admin in db.new or normal in db.new:
            await db.commit()
            await db.refresh(admin)
            await db.refresh(normal)
        return admin, normal


@pytest_asyncio.fixture
async def seed_users():
    """异步夹具：确保 admin/demo_user 存在并返回 (admin, normal)。"""
    return await _ensure_seed_users()
