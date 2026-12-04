"""方案补齐回归：Agent 调用契约、trace_id 全链路、事件信封顶层字段、
Pro LangChain 适配层诚实降级、Neo4j 扩展查询与运行指标端点。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.base import Base
from app.models.pro import OutboxEvent
from app.services import task_service


@pytest_asyncio.fixture(autouse=True)
async def _reset_redis_pools():
    """本文件涉及 API 层真实 Redis 读取：跨事件循环前必须重置连接池。"""
    from app.core import redis_client

    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    from app.db import engine

    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


async def _session(tmp_path, name="contract.db"):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _parsed():
    return {
        "subtasks": [
            {"node_id": "1", "agent_type": "code_agent", "description": "实现", "dependencies": []}
        ],
        "constraints": {"language": "python"},
    }


# ─── 1. 任务创建生成 trace_id（方案 5.1） ─────────────────────────────


@pytest.mark.asyncio
async def test_task_creation_generates_trace_id(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path, "trace.db")
    from app.models.intent import Intent

    async with Session() as db:
        db.add(
            Intent(
                id="i-trace",
                user_input="写一个服务",
                status="parsed",
                parsed=_parsed(),
                owner_id="u-1",
            )
        )
        await db.commit()

    async def _no_agent(*args, **kwargs):
        return None

    monkeypatch.setattr(task_service, "_match_best_agent", _no_agent)

    async with Session() as db:
        task = await task_service.create_task_from_intent(db, "i-trace", owner_id="u-1")
        assert task.trace_id and task.trace_id.startswith("trace_")
    await engine.dispose()


# ─── 2. Agent 调用契约字段（方案 8.4） ────────────────────────────────


def test_agent_dispatch_contract_fields_present():
    """IoA REQUEST 必须携带 execution_id/node_id/invocation_seq/idempotency_key/trace_id。"""
    src = Path("app/core/execution_engine.py").read_text(encoding="utf-8")
    for key in (
        '"execution_id"',
        '"node_id"',
        '"invocation_seq"',
        '"idempotency_key"',
        '"trace_id"',
    ):
        assert key in src, f"dispatch content 缺少契约字段 {key}"


# ─── 3. 事件信封顶层字段（方案 7.3） ──────────────────────────────────


def test_outbox_envelope_promotes_contract_fields():
    from app.pro.outbox import _envelope

    row = OutboxEvent(
        event_id="evt-x",
        event_type="task.status_changed",
        aggregate_id="t-1",
        partition_key="t-1",
        payload={
            "task_id": "t-1",
            "execution_id": "exec-1",
            "runtime_profile": "pro",
            "state_version": 7,
            "trace_id": "trace_abc",
            "status": "running",
        },
    )
    env = _envelope(row)
    for key in ("task_id", "execution_id", "runtime_profile", "state_version", "trace_id"):
        assert env[key] == row.payload[key]
    # 业务字段仍在 payload，旧消费者不受影响
    assert env["payload"]["status"] == "running"


# ─── 4. Pro LangChain 适配层诚实降级（方案 7.2） ──────────────────────


@pytest.mark.asyncio
async def test_pro_chat_falls_back_to_builtin_openai(monkeypatch):
    from app.pro.llm_adapter import pro_chat_completion

    monkeypatch.setattr(settings, "pro_langchain_enabled", False)
    called = {}

    async def fake_builtin(config, messages, temperature=0.3):
        called["ok"] = True
        return "builtin-text"

    monkeypatch.setattr("app.core.llm_client.chat_completion_with_config", fake_builtin)
    config = SimpleNamespace(
        model="m", api_key="k", base_url="", api_format="openai_chat"
    )
    result = await pro_chat_completion(config, [{"role": "user", "content": "hi"}])
    assert result.text == "builtin-text"
    assert result.backend == "builtin-openai-sdk"
    assert called["ok"]


@pytest.mark.asyncio
async def test_pro_chat_falls_back_to_builtin_anthropic(monkeypatch):
    from app.pro.llm_adapter import pro_chat_completion

    monkeypatch.setattr(settings, "pro_langchain_enabled", False)

    async def fake_builtin(config, messages, temperature=0.3):
        return "anthropic-text"

    monkeypatch.setattr("app.core.llm_client.chat_completion_with_config", fake_builtin)
    config = SimpleNamespace(
        model="m", api_key="k", base_url="https://api.anthropic.com",
        api_format="anthropic_messages",
    )
    result = await pro_chat_completion(config, [{"role": "user", "content": "hi"}])
    assert result.backend == "builtin-anthropic-sdk"


@pytest.mark.asyncio
async def test_pro_chat_uses_langchain_when_available(monkeypatch):
    import app.pro.llm_adapter as adapter
    from app.pro.llm_adapter import ProModelCall

    monkeypatch.setattr(settings, "pro_langchain_enabled", True)
    monkeypatch.setattr(adapter, "_langchain_openai_cls", object())
    monkeypatch.setattr(adapter, "_langchain_checked", True)

    async def fake_lc(config, messages, temperature):
        return ProModelCall(text="lc-text", backend="langchain-chatopenai")

    monkeypatch.setattr(adapter, "_chat_langchain_openai", fake_lc)
    config = SimpleNamespace(
        model="m", api_key="k", base_url="", api_format="openai_chat"
    )
    result = await adapter.pro_chat_completion(config, [{"role": "user", "content": "hi"}])
    assert result.backend == "langchain-chatopenai"
    assert result.text == "lc-text"


# ─── 5. Neo4j 扩展查询在未启用时安全返回（方案 7.7 / 11.5） ────────────


@pytest.mark.asyncio
async def test_neo4j_extensions_disabled_are_safe(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", False)
    related = await extensions.related_concepts("a", "b", owner_id="u")
    assert related == {"enabled": False, "paths": []}
    proj = await extensions.project_concepts("p-1", owner_id="u")
    assert proj == {"enabled": False, "concepts": []}
    rebuilt = await extensions.rebuild_graph_projection()
    assert rebuilt["enabled"] is False


def test_neo4j_rebuild_uses_postgres_master_data():
    """全量重建必须以 PostgreSQL Ontology 主数据为唯一写入入口。"""
    src = Path("app/pro/extensions.py").read_text(encoding="utf-8")
    assert "OntologyConcept" in src
    assert "KnowledgeArticle" in src
    assert "rebuild_graph_projection" in src


# ─── 6. 运行指标端点（方案 12.1） ─────────────────────────────────────


@pytest.mark.asyncio
async def test_ops_metrics_requires_admin(seed_users):
    import httpx

    from app.core import jwt_keys
    from app.main import app

    admin, _normal = seed_users
    transport = httpx.ASGITransport(app=app)
    admin_headers = {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": admin.id, "type": "access", "role": admin.role})
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 管理员可读，且跨档隔离违规恒为零（方案 12.1）
        resp = await client.get("/api/v1/ops/metrics", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "tasks_by_profile" in body
        assert body["cross_profile_violations"] == 0
        assert "publish_latency" in body["outbox"]

        # 非管理员（假用户）被拒绝
        fake_headers = {
            "Authorization": "Bearer "
            + jwt_keys.encode({"sub": "u-not-exist", "type": "access", "role": "user"})
        }
        resp_user = await client.get("/api/v1/ops/metrics", headers=fake_headers)
        assert resp_user.status_code in (401, 403)
        resp_anon = await client.get("/api/v1/ops/metrics")
        assert resp_anon.status_code in (401, 403)


# ─── 7. 迁移与 Compose 契约 ───────────────────────────────────────────


def test_k8s_manifests_cover_required_workloads():
    """方案 7.6 九类工作负载必须在 manifests 中可追溯。"""
    deploy_dir = Path("../deploy/k8s")
    # 清单已按 kustomize 标准布局拆为 base/ + overlays/，递归收集才能覆盖 base
    joined = "\n".join(
        p.read_text(encoding="utf-8")
        for p in deploy_dir.rglob("*.yaml")
    )
    for name in (
        "iacp-api", "flash-worker", "pro-worker", "notification-worker",
        "knowledge-worker", "neo4j-sync-worker", "iacp-websocket",
        "iacp-agents", "iacp-web",
    ):
        assert f"name: {name}" in joined, f"K8s manifests 缺少工作负载 {name}"


def test_compose_includes_agents_service():
    src = Path("../docker-compose.yml").read_text(encoding="utf-8")
    assert "launch_agents.py" in src
    assert "PLATFORM_URL" in src
