"""核心工具与安全基础设施的行覆盖补充。"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.core import consumer_health, default_agents, instance, kms, observability, paths
from app.core.origin_guard import _loopback_aliases, request_origin
from app.core.time_utils import canonical_ts, iso_utc
from app.core.totp import verify_code
from app.db import async_session, engine
from app.main import app
from app.schemas.auth import LoginRequest, PasswordChange, RegisterRequest


def test_time_serialization_covers_naive_aware_and_none():
    naive = datetime(2026, 1, 1, 12, 0, 0)
    aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    assert iso_utc(None) is None
    assert iso_utc(naive).endswith("+00:00")
    assert iso_utc(aware).startswith("2026-01-01T04:00:00")
    assert canonical_ts(None) == ""
    assert canonical_ts(aware) == "2026-01-01T04:00:00"
    assert canonical_ts(naive) == "2026-01-01T12:00:00"


def test_totp_rejects_empty_and_malformed_codes():
    assert verify_code("", "123456") is False
    assert verify_code("SECRET", "") is False
    assert verify_code("SECRET", "abc") is False


def test_instance_id_reads_pod_name(monkeypatch):
    instance.instance_id.cache_clear()
    monkeypatch.setenv("POD_NAME", "pod-abc")
    assert instance.instance_id() == "pod-abc"
    instance.instance_id.cache_clear()


def test_swallowed_exception_levels_and_counters():
    observability.reset_swallowed_counts()
    observability.log_swallowed("cov", "info", None, level="info")
    observability.log_swallowed("cov", "debug", None, level="debug")
    observability.log_swallowed("cov", "warn", RuntimeError("x"))
    assert observability.swallowed_counts()["cov:info"] == 1
    assert observability.swallowed_counts()["cov:debug"] == 1
    assert observability.swallowed_counts()["cov:warn"] == 1
    observability.reset_swallowed_counts()
    assert observability.swallowed_counts() == {}


def test_consumer_health_describe_and_reset():
    consumer_health.reset("cov-topic")
    consumer_health.mark("cov-topic", True)
    consumer_health.mark("cov-topic-down", False)
    assert "cov-topic=up" in consumer_health.describe()
    assert "cov-topic-down=down" in consumer_health.describe()
    alive, total = consumer_health.snapshot()
    assert total >= 2 and alive >= 1
    consumer_health.reset("cov-topic", "cov-topic-down")
    assert "cov-topic=" not in consumer_health.describe()


def test_paths_fall_back_when_config_import_fails(monkeypatch):
    # 正常路径：真实 settings 里未配置时为默认空串（生产由环境变量覆盖）
    assert paths._from_settings("projects_root") == ""
    monkeypatch.setitem(sys.modules, "app.config", SimpleNamespace())
    assert paths._from_settings("projects_root") == ""


def test_file_kms_store_ignores_chmod_failure(monkeypatch, tmp_path):
    target = tmp_path / "nested" / "ring.json"

    def _deny(*args, **kwargs):
        raise OSError("chmod denied")

    monkeypatch.setattr(os, "chmod", _deny)
    provider = kms.FileKMS(str(target))
    provider.store_ring([{"kid": "k1"}])
    assert provider.load_ring() == [{"kid": "k1"}]


def test_loopback_aliases_and_origin_extraction():
    assert _loopback_aliases("https://example.com") == {"https://example.com"}
    aliases = _loopback_aliases("http://localhost:5173")
    assert "http://127.0.0.1:5173" in aliases
    assert "http://localhost:5173" in aliases


@pytest.mark.asyncio
async def test_origin_guard_blocks_cross_site_write():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        blocked = await client.post(
            "/api/v1/auth/login",
            json={"username": "x", "password": "y"},
            headers={"Origin": "http://evil.example"},
        )
        assert blocked.status_code == 403
    await engine.dispose()


@pytest.mark.asyncio
async def test_seed_default_agents_skips_empty_and_existing():
    from sqlalchemy import delete

    from app.models.agent import Agent

    async with async_session() as db:
        assert await default_agents.seed_default_agents(db, "") == 0

    owner = f"covx-{uuid.uuid4().hex[:8]}"
    async with async_session() as db:
        created = await default_agents.seed_default_agents(db, owner)
        await db.commit()
        assert created == 4
        assert await default_agents.seed_default_agents(db, owner) == 0
    async with async_session() as db:
        await db.execute(delete(Agent).where(Agent.owner_id == owner))
        await db.commit()


def test_auth_schema_password_validators():
    with pytest.raises(ValidationError):
        RegisterRequest(username="abc", password="short1")
    with pytest.raises(ValidationError):
        RegisterRequest(username="abc", password="onlyletters")
    with pytest.raises(ValidationError):
        RegisterRequest(username="abc", password="密" * 30 + "a1")
    with pytest.raises(ValidationError):
        LoginRequest(username="u", password="密" * 30)
    with pytest.raises(ValidationError):
        PasswordChange(current_password="密" * 30, new_password="abc12345")
    ok = PasswordChange(current_password="oldpass1", new_password="newpass1")
    assert ok.new_password == "newpass1"


def test_request_origin_prefers_referer():
    request = SimpleNamespace(headers={"origin": "", "referer": "https://a.example/path"})
    assert request_origin(request) == "https://a.example"
