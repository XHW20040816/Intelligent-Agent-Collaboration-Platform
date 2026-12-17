from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.deps import check_system_health
from app.api.v1.router import health as versioned_health
from app.api.v1.system import system_health
from app.main import app, health, health_live, health_ready, lifespan


class FakeConnection:
    async def execute(self, statement):
        return None


class FakeEngine:
    def connect(self):
        class Context:
            async def __aenter__(self):
                return FakeConnection()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        return Context()


class FailingEngine:
    def connect(self):
        class Context:
            async def __aenter__(self):
                raise RuntimeError("database unavailable")

            async def __aexit__(self, exc_type, exc, tb):
                return False

        return Context()


@pytest.mark.asyncio
async def test_health_reports_database_and_redis(monkeypatch):
    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FakeEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)

    expected = {
        "status": "ok",
        "database": "connected",
        "redis": "connected",
    }
    # 详细状态由内部函数提供，公共 /health 只暴露整体状态
    result = await check_system_health()
    for key, value in expected.items():
        assert result[key] == value
    # 并发占用是运行时快照，只断言结构存在
    assert {"tasks", "subtasks", "evidence"} <= set(result["concurrency"])

    # 公开 /health 额外如实上报图投影三态（disabled / in-cluster / managed）
    assert await health() == {"status": "ok", "graph": result["graph"]}
    assert await versioned_health() == {"status": "ok"}


@pytest.mark.asyncio
async def test_system_health_requires_login_and_hides_storage_details(monkeypatch):
    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FakeEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)
    monkeypatch.setattr(
        "app.services.storage.storage_health",
        lambda: {
            "backend": "oss",
            "ok": True,
            "bucket": "should-not-leak",
            "endpoint": "oss-cn-hangzhou.aliyuncs.com",
        },
    )

    anonymous = SimpleNamespace(state=SimpleNamespace(user=None))
    with pytest.raises(HTTPException) as exc:
        await system_health(anonymous)
    assert exc.value.status_code == 401

    request = SimpleNamespace(state=SimpleNamespace(user={"id": 1, "role": "user"}))
    payload = await system_health(request)
    assert payload["database"] == "connected"
    assert payload["redis"] == "connected"
    assert payload["graph"] in {"disabled", "in-cluster", "managed"}
    assert payload["storage"] == {"backend": "oss", "ok": True}


@pytest.mark.asyncio
async def test_versioned_health_reports_degraded_when_database_down(monkeypatch):
    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FailingEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)

    detailed = await check_system_health()
    assert detailed["status"] == "degraded"
    assert detailed["database"] == "disconnected"
    assert detailed["redis"] == "connected"

    # 公开探活结果不包含内部组件细节
    assert await versioned_health() == {"status": "degraded"}


@pytest.mark.asyncio
async def test_lifespan_fails_fast_when_schema_missing(monkeypatch):
    async def not_ready():
        return False

    monkeypatch.setattr("app.main._check_schema", not_ready)

    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        async with lifespan(app):
            pass


# ─── 探针语义：liveness 不查依赖，readiness 查依赖 ────────────────────


@pytest.mark.asyncio
async def test_liveness_ignores_broken_dependencies(monkeypatch):
    """数据库挂掉时 liveness 仍必须 200：否则 kubelet 会重启所有 API 副本。

    重启修不好下游，反而在重启窗口里让可用副本归零。
    """
    monkeypatch.setattr("app.api.deps.engine", FailingEngine())

    payload = await health_live()

    assert payload["status"] == "alive"
    assert payload["instance"]
    # 不泄露数据库/Redis 等内部组件状态
    assert set(payload) == {"status", "instance", "workload"}


@pytest.mark.asyncio
async def test_readiness_returns_503_when_dependencies_are_down(monkeypatch):
    """依赖不可用要摘流量（503），但不能让容器重启。"""
    from fastapi import Response

    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FailingEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)

    response = Response()
    payload = await health_ready(response)

    assert response.status_code == 503
    assert payload["status"] == "not_ready"


@pytest.mark.asyncio
async def test_readiness_returns_200_when_dependencies_are_healthy(monkeypatch):
    from fastapi import Response

    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FakeEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)

    response = Response()
    payload = await health_ready(response)

    assert response.status_code == 200
    assert payload["status"] == "ready"
