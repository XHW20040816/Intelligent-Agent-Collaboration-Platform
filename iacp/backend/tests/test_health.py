import pytest

from app.api.v1.router import health as versioned_health
from app.main import app, health, lifespan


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
    result = await health()
    for key, value in expected.items():
        assert result[key] == value
    # 并发占用是运行时快照，只断言结构存在
    assert {"tasks", "subtasks", "evidence"} <= set(result["concurrency"])

    versioned = await versioned_health()
    for key, value in expected.items():
        assert versioned[key] == value


@pytest.mark.asyncio
async def test_versioned_health_reports_degraded_when_database_down(monkeypatch):
    async def healthy_redis():
        return True, "connected"

    monkeypatch.setattr("app.api.deps.engine", FailingEngine())
    monkeypatch.setattr("app.api.deps.redis_health_check", healthy_redis)

    result = await versioned_health()

    assert result["status"] == "degraded"
    assert result["database"] == "disconnected"
    assert result["redis"] == "connected"


@pytest.mark.asyncio
async def test_lifespan_fails_fast_when_schema_missing(monkeypatch):
    async def not_ready():
        return False

    monkeypatch.setattr("app.main._check_schema", not_ready)

    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        async with lifespan(app):
            pass
