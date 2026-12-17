"""杂项覆盖：Agent 密钥工具、执行后台调度、应用 lifespan 分支。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core import execution_runner
from app.schemas.agent import (
    AgentCreate,
    AgentResponse,
    _build_cipher,
    _get_ciphers,
    hash_api_key,
    mask_api_key,
    mask_encrypted_key,
)

# ─── Agent 密钥工具 ──────────────────────────────────────────────────


def test_build_cipher_rejects_empty_and_invalid():
    with pytest.raises(RuntimeError):
        _build_cipher("")
    # 短密钥走 sha256 派生
    assert _build_cipher("short-key") is not None
    with pytest.raises(RuntimeError):
        _build_cipher("!" * 44)


def test_get_ciphers_requires_configured_key(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "encryption_key", "")
    with pytest.raises(RuntimeError):
        _get_ciphers()
    monkeypatch.setattr(settings, "encryption_key", " , ")
    with pytest.raises(RuntimeError):
        _get_ciphers()


def test_key_hash_and_mask_helpers():
    assert hash_api_key("abc").startswith("sha256:")
    assert mask_api_key("12345678") == "12****78"
    assert mask_api_key("123456789") == "1234****6789"
    assert mask_encrypted_key("cipher", "abcd") == "****abcd"
    assert mask_encrypted_key("cipher") == "已加密"


def test_agent_schema_validators_and_serializer():
    with pytest.raises(ValidationError):
        AgentCreate(name="   ", type="code")
    with pytest.raises(ValidationError):
        AgentCreate(name="a", type="  ")
    created = AgentCreate(name=" a ", type=" CODE ")
    assert created.name == "a" and created.type == "code"

    response = AgentResponse(
        id="a",
        name="n",
        type="code",
        model="",
        api_format="openai_chat",
        capabilities=[],
        description="",
        status="online",
        endpoint="",
        registered_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        last_heartbeat=None,
    )
    data = response.model_dump()
    assert data["registered_at"].endswith("+00:00")
    assert data["last_heartbeat"] is None


# ─── 执行后台调度 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execution_runner_gate_and_timeout(monkeypatch):
    failed: list[tuple] = []

    async def _fail(task_id, reason):
        failed.append((task_id, reason))

    monkeypatch.setattr(execution_runner, "_fail_task", _fail)

    async def _reject(timeout=None, on_wait=None):
        from app.core.concurrency import ConcurrencyWaitTimeout

        raise ConcurrencyWaitTimeout("busy")

    monkeypatch.setattr(
        execution_runner,
        "task_gate",
        lambda: SimpleNamespace(acquire=_reject, release=lambda: None),
    )
    await execution_runner.run_execution_with_timeout("t1")
    assert failed and failed[-1][1].startswith("系统繁忙")

    async def _accept(timeout=None, on_wait=None):
        return None

    monkeypatch.setattr(
        execution_runner,
        "task_gate",
        lambda: SimpleNamespace(acquire=_accept, release=lambda: None),
    )

    async def _timeout(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(execution_runner, "execute_task", _timeout)
    await execution_runner.run_execution_with_timeout("t2")
    assert failed[-1][1].startswith("execution timeout")


@pytest.mark.asyncio
async def test_execution_runner_background_callback_branches(monkeypatch):
    async def _raise(task_id, preclaimed=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(execution_runner, "run_execution_with_timeout", _raise)
    task = execution_runner.dispatch_background("t3")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert task not in execution_runner._background_tasks

    async def _cancel(task_id, preclaimed=False):
        raise asyncio.CancelledError()

    monkeypatch.setattr(execution_runner, "run_execution_with_timeout", _cancel)
    task = execution_runner.dispatch_background("t4")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert task not in execution_runner._background_tasks


# ─── 应用 lifespan（自动扩缩容分支） ────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_enables_autoscaler(monkeypatch):
    import app.main as main_mod
    from app.services import permission_registry

    started: list[str] = []

    async def _noop(*args, **kwargs):
        return 0

    def _noop_sync(*args, **kwargs):
        return None

    async def _loop(name):
        started.append(name)
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    async def _check_schema():
        return True

    async def _load_roles(session):
        return None

    async def _seed(session):
        return None

    async def _ensure(session):
        return None

    async def _subscribe():
        return None

    async def _registry():
        return None

    monkeypatch.setattr(main_mod, "_check_schema", _check_schema)
    monkeypatch.setattr(main_mod, "get_worker_count", lambda: 1)
    monkeypatch.setattr(main_mod, "is_production", lambda: True)
    monkeypatch.setattr(main_mod, "refresh_worker_registry", _noop)
    async def _warn_failed():
        raise ValueError("warn backend down")

    monkeypatch.setattr(main_mod, "_warn_open_registration", _warn_failed)
    monkeypatch.setattr(main_mod, "recover_orphan_tasks", _noop)
    monkeypatch.setattr(main_mod, "fail_stale_parsing_intents", _noop)
    monkeypatch.setattr(main_mod, "schedule_discovery_index_rebuild", _noop_sync)
    monkeypatch.setattr(main_mod, "unregister_worker", _noop)
    monkeypatch.setattr(main_mod, "close_redis", _noop)
    monkeypatch.setattr("app.core.execution_router.is_external_mode", lambda: True)
    monkeypatch.setattr(main_mod.settings, "autoscaler_enabled", True)
    monkeypatch.setattr(main_mod.settings, "trust_proxy_headers", True)
    monkeypatch.setattr(
        "app.core.role_sync.load_roles", _load_roles
    )
    monkeypatch.setattr(
        "app.core.role_sync.role_sync_loop", lambda: _loop("role_sync")
    )
    monkeypatch.setattr(permission_registry, "seed_builtin_points", _seed)
    monkeypatch.setattr(permission_registry, "ensure_loaded", _ensure)
    monkeypatch.setattr(permission_registry, "subscribe_invalidation", _subscribe)
    monkeypatch.setattr(main_mod, "_orphan_watchdog_loop", lambda: _loop("watchdog"))
    monkeypatch.setattr(main_mod, "_worker_registry_loop", lambda: _loop("registry"))
    monkeypatch.setattr(main_mod, "_message_cleanup_loop", lambda: _loop("cleaner"))
    monkeypatch.setattr(main_mod, "_jwt_rotation_loop", lambda: _loop("jwt"))
    monkeypatch.setattr(main_mod, "_autoscaler_loop", lambda: _loop("autoscaler"))

    async with main_mod.lifespan(SimpleNamespace()):
        await asyncio.sleep(0)
    assert "autoscaler" in started
