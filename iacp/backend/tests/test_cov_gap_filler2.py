# -*- coding: utf-8 -*-
"""覆盖率收尾：最后一轮零散缺口（API 指标、配置兜底、权限规则、zip 检测等）。"""
from __future__ import annotations

import asyncio
import builtins
import io
import os
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.db import async_session
from app.main import app

BASE = "http://testserver"


def _u(prefix: str = "covz") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _device_headers() -> dict:
    return {"X-Device-Id": f"covz-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with _make_client() as client:
        resp = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "Admin@12345"},
            headers=_device_headers(),
        )
        assert resp.status_code == 200, resp.text
        yield client


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ── ops 指标：Redis 有值 / 不可用 ─────────────────────────────────────
@pytest.mark.asyncio
async def test_ops_neo4j_last_sync_metric(admin_client, monkeypatch):
    import app.core.redis_client as rc
    from app.workers.neo4j_worker import NEO4J_LAST_SYNC_KEY

    redis = await rc.get_redis()
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    await redis.set(NEO4J_LAST_SYNC_KEY, stamp)
    try:
        resp = await admin_client.get("/api/v1/ops/metrics")
        assert resp.status_code == 200
        sync = resp.json()["neo4j_sync"]
        assert sync["at"] == stamp and sync["lag_seconds"] >= 0
    finally:
        await redis.delete(NEO4J_LAST_SYNC_KEY)

    async def _down():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rc, "get_redis", _down)
    resp2 = await admin_client.get("/api/v1/ops/metrics")
    assert resp2.status_code == 200
    assert resp2.json().get("neo4j_sync") is None


# ── config：密钥文件读失败 + 两次写竞争 ──────────────────────────────
def test_ensure_encryption_key_write_race(monkeypatch):
    import app.config as config_mod

    monkeypatch.setattr(config_mod.settings, "encryption_key", "")
    real_open = builtins.open

    def _fake_open(path, *args, **kwargs):
        if str(path).endswith(".encryption_key"):
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    def _fake_os_open(*args, **kwargs):
        raise FileExistsError("exists")

    monkeypatch.setattr(builtins, "open", _fake_open)
    monkeypatch.setattr(os, "open", _fake_os_open)
    config_mod._ensure_encryption_key()
    assert config_mod.settings.encryption_key


# ── container：requirements.txt 读取失败 ─────────────────────────────
def test_container_manifest_read_error(monkeypatch, tmp_path):
    from app.core import container

    (tmp_path / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    real_read_text = Path.read_text

    def _fake_read_text(self, *args, **kwargs):
        if self.name == "requirements.txt":
            raise OSError("permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fake_read_text)
    assert container._dependency_manifest_reason("python", tmp_path) == ""


# ── execution_router：Pro 后台任务取消 ───────────────────────────────
@pytest.mark.asyncio
async def test_pro_background_cancelled(monkeypatch):
    import app.pro.graph as graph_mod
    from app.core import execution_router

    async def _cancel(task_id, preclaimed=False):
        raise asyncio.CancelledError

    monkeypatch.setattr(graph_mod, "run_pro_execution", _cancel)
    bg = execution_router.dispatch_pro_background("task-cancel")
    for _ in range(3):
        await asyncio.sleep(0)
    assert bg.done() and bg not in execution_router._pro_background_tasks


# ── agent_service：重建任务收尾补跑 ──────────────────────────────────
@pytest.mark.asyncio
async def test_rebuild_worker_reschedules(monkeypatch):
    from app.services import agent_service

    class _CM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    calls = {"n": 0}

    async def _rebuild(_session):
        calls["n"] += 1
        agent_service._rebuild_pending = True
        raise RuntimeError("rebuild failed")

    scheduled = {"n": 0}
    monkeypatch.setattr("app.db.async_session", lambda: _CM())
    monkeypatch.setattr(agent_service, "rebuild_discovery_index", _rebuild)
    monkeypatch.setattr(
        agent_service,
        "schedule_discovery_index_rebuild",
        lambda: scheduled.__setitem__("n", scheduled["n"] + 1),
    )
    agent_service._rebuild_task = object()
    agent_service._rebuild_pending = False
    with pytest.raises(RuntimeError):
        await agent_service._rebuild_discovery_index_worker()
    assert calls["n"] == 1 and scheduled["n"] == 1
    assert agent_service._rebuild_task is None
    agent_service._rebuild_pending = False


# ── audit_chain：锚点行缺失 ──────────────────────────────────────────
@pytest.mark.asyncio
async def test_audit_chain_anchor_row_missing():
    from app.models.audit_log import AuditLog
    from app.models.config import SystemConfig
    from app.services import audit_chain

    anchor = f"cov-anchor-{uuid.uuid4().hex}"
    row = AuditLog(id=_u("audit"), action="cov.anchor", hash=f"h-{anchor}", prev_hash="")
    async with async_session() as db:
        db.add(SystemConfig(key=audit_chain.ANCHOR_KEY, value=anchor))
        db.add(row)
        await db.commit()
    try:
        async with async_session() as db:
            result = await audit_chain.verify(db)
        assert result["valid"] is False
        assert result["reason"] == "anchor row missing"
    finally:
        async with async_session() as db:
            await db.execute(delete(AuditLog).where(AuditLog.id == row.id))
            await db.execute(
                delete(SystemConfig).where(SystemConfig.key == audit_chain.ANCHOR_KEY)
            )
            await db.commit()


# ── device_risk：flush 冲突回查 / high 档 ────────────────────────────
class _ScalarResult:
    def __init__(self, row):
        self._row = row

    def scalars(self):
        return self

    def first(self):
        return self._row


class _FlushConflictSession:
    def __init__(self, row):
        self.row = row
        self.reads = 0

    async def execute(self, _stmt):
        self.reads += 1
        return _ScalarResult(None if self.reads == 1 else self.row)

    def add(self, _obj):
        return None

    async def flush(self):
        raise RuntimeError("unique conflict")

    async def rollback(self):
        return None


class _ReadSession:
    async def execute(self, _stmt):
        return _ScalarResult(SimpleNamespace(trust_score=0.0))


@pytest.mark.asyncio
async def test_device_trust_flush_conflict():
    from app.services import device_risk

    row = SimpleNamespace(trust_score=80.0)
    db = _FlushConflictSession(row)
    got = await device_risk._trust(db, "hash-x")
    assert got is row


@pytest.mark.asyncio
async def test_device_risk_high_level(monkeypatch):
    from app.services import device_risk

    async def _count(key, _window):
        return 1 if key.startswith("login_ip:") else 0

    monkeypatch.setattr(device_risk, "rate_limit_count", _count)
    risk = await device_risk.assess(_ReadSession(), client_id="1.2.3.4", device_id="dev-x")
    assert risk["level"] == "high"


# ── permission_registry：内置点补种 / 规则校验 / 更新分支 ────────────
@pytest.mark.asyncio
async def test_permission_seed_and_rule_upsert():
    from app.models.permission import PathRule, PermissionPoint
    from app.services import permission_registry as pr

    first = pr.BUILTIN_POINTS[0]["key"]
    async with async_session() as db:
        await db.execute(delete(PermissionPoint).where(PermissionPoint.key == first))
        await db.commit()
        await pr.seed_builtin_points(db)
        again = (
            await db.execute(select(PermissionPoint).where(PermissionPoint.key == first))
        ).scalars().first()
        assert again is not None

    with pytest.raises(ValueError):
        pr._assert_rule_allowed("", True)
    with pytest.raises(ValueError):
        pr._assert_rule_allowed("/api/v1/cov-none", False)

    rule_id = _u("rule")
    prefix = f"/api/v1/{uuid.uuid4().hex[:8]}"
    try:
        async with async_session() as db:
            db.add(PathRule(id=rule_id, prefix=prefix, method_scope="GET", permission=""))
            await db.commit()
            updated = await pr.upsert_path_rule(
                db, rule_id, prefix + "/x", "WRITE", "cov:write"
            )
        assert updated["id"] == rule_id
        assert updated["prefix"].endswith("/x")
        assert updated["method_scope"] == "WRITE"
    finally:
        async with async_session() as db:
            await db.execute(delete(PathRule).where(PathRule.id == rule_id))
            await db.commit()


# ── zip_inspect：文件名/读取异常/探针清理 ───────────────────────────
def test_zip_inspect_name_and_open_errors(monkeypatch, tmp_path):
    from app.services import zip_inspect

    p1 = tmp_path / "name.zip"
    p1.write_bytes(_zip_bytes({"MZpayload.txt": b"plain text"}))
    result = zip_inspect.inspect_zip_safety(p1)
    assert result["entries"] == 1 and result["executables"] == []

    p2 = tmp_path / "open.zip"
    p2.write_bytes(_zip_bytes({"boom.txt": b"x", "inner.zip": _zip_bytes({})}))
    real_open = zipfile.ZipFile.open

    def _fake_open(self, info, *args, **kwargs):
        name = getattr(info, "filename", str(info))
        if name in ("boom.txt", "inner.zip"):
            raise OSError("read failed")
        return real_open(self, info, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", _fake_open)
    result2 = zip_inspect.inspect_zip_safety(p2)
    assert result2["nested"] == []

    monkeypatch.undo()
    p3 = tmp_path / "probe.zip"
    p3.write_bytes(_zip_bytes({"inner.zip": _zip_bytes({"a.txt": b"a"})}))
    real_unlink = Path.unlink

    def _fake_unlink(self, *args, **kwargs):
        if self.name.startswith("_zip_probe_"):
            raise OSError("busy")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _fake_unlink)
    result3 = zip_inspect.inspect_zip_safety(p3)
    assert result3["nested"]
