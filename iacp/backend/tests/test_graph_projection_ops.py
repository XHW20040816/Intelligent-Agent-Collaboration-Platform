"""图投影对账/自愈与 /ops/graph 端点测试。

覆盖三类证据：
1. 事实侧 payload 抽取（事件优先 + 业务表兜底 + 子任务级血缘不丢）；
2. 对账/补写/幂等（缺失 → 补齐 → 0 缺失；重放两遍计数不变）；
3. 运维端点权限与降级（Neo4j 关闭 / driver 不可用）。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.base import Base
from app.services import graph_projection


def _admin_headers(user) -> dict:
    from app.core import jwt_keys

    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": user.id, "type": "access", "role": user.role})
    }


def _user_headers() -> dict:
    from app.core import jwt_keys

    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": "u-missing", "type": "access", "role": "user"})
    }


def _client() -> httpx.AsyncClient:
    from app.main import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


# ─── 假图库：用集合模拟节点，run() 按查询语义返回计数/键 ─────────────


class _FakeResult:
    def __init__(self, *, rows=(), one=None):
        self._rows = list(rows)
        self._one = one

    def __aiter__(self):
        async def _gen():
            for row in self._rows:
                yield row

        return _gen()

    async def single(self):
        return self._one


class _FakeGraph:
    def __init__(self):
        self.concepts: set[tuple[str, str]] = set()
        self.tasks: set[tuple[str, str]] = set()
        self.extra_concepts: set[tuple[str, str]] = set()
        self.fail = False
        self.queries: list[str] = []

    def session(self):
        graph = self

        class _Session:
            async def __aenter__(self):
                if graph.fail:
                    raise RuntimeError("neo4j down")
                return self

            async def __aexit__(self, *exc):
                return False

            async def execute_write(self, fn):
                if graph.fail:
                    raise RuntimeError("neo4j down")
                return await fn(self)

            async def run(self, query, **kwargs):
                graph.queries.append(query)
                if "MERGE (c:Concept" in query:
                    graph.concepts.add((kwargs["concept_id"], kwargs["owner_id"]))
                    return _FakeResult()
                if "MERGE (t:Task" in query or "MERGE (s:SubTask" in query:
                    if kwargs.get("task_id") and kwargs.get("owner_id"):
                        graph.tasks.add((kwargs["task_id"], kwargs["owner_id"]))
                    return _FakeResult()
                if "count(n)" in query:
                    return _FakeResult(
                        one=(len(graph.concepts) + len(graph.tasks) + len(graph.extra_concepts),)
                    )
                if "count(c)" in query:
                    return _FakeResult(one=(len(graph.concepts) + len(graph.extra_concepts),))
                if "count(t)" in query:
                    return _FakeResult(one=(len(graph.tasks),))
                if "count(r)" in query:
                    return _FakeResult(one=(len(graph.tasks),))
                if "STARTS WITH" in query:
                    return _FakeResult(
                        rows=[
                            {"concept_id": c, "owner_id": o} for c, o in graph.concepts
                        ]
                    )
                if "MATCH (t:Task)" in query:
                    return _FakeResult(
                        rows=[{"task_id": t, "owner_id": o} for t, o in graph.tasks]
                    )
                return _FakeResult()

        return _Session()


def _patch_graph(monkeypatch, graph: _FakeGraph | None):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    monkeypatch.setattr(extensions, "neo4j_available", lambda: True)
    monkeypatch.setattr(extensions, "_get_driver", lambda: graph)


async def _session(tmp_path: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'graph.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(db):
    from app.models.pro import OutboxEvent
    from app.models.task import SubTask, Task

    db.add(
        Task(
            id="t1",
            owner_id="u1",
            status="completed",
            runtime_profile="pro",
            execution_id="exec-1",
            engine_version="pro-langgraph-v1",
            dag_definition={},
        )
    )
    db.add(
        SubTask(
            id="s1",
            task_id="t1",
            node_id="n1",
            status="completed",
            input_data={"agent_type": "code_agent", "files": ["a.py"]},
            completed_at=datetime(2026, 12, 13, 10, 0, 0),
        )
    )
    # 事件源里的概念与业务表一致；额外放一条非 agent 概念，确认不会被算进运行期投影
    db.add(
        OutboxEvent(
            event_id="e1",
            event_type="ontology.changed",
            aggregate_id="t1",
            partition_key="t1",
            payload={
                "concept_id": "agent:code_agent",
                "name": "code_agent",
                "owner_id": "u1",
                "task_id": "t1",
                "node_id": "n1",
            },
            status="published",
        )
    )
    db.add(
        OutboxEvent(
            event_id="e2",
            event_type="ontology.changed",
            aggregate_id="t1",
            partition_key="t1",
            payload={
                "concept_id": "biz:order",
                "name": "订单",
                "owner_id": "u1",
            },
            status="published",
        )
    )
    await db.commit()


@pytest_asyncio.fixture
async def db(tmp_path):
    engine, Session = await _session(tmp_path)
    async with Session() as session:
        await _seed(session)
        yield session
    await engine.dispose()


# ─── 事实侧抽取 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_expected_payloads_keep_subtask_lineage(db, monkeypatch):
    monkeypatch.setattr(settings, "neo4j_reconcile_max_rows", 100)
    expected = await graph_projection.expected_payloads(db)

    assert set(expected["concepts"]) == {("agent:code_agent", "u1")}
    assert expected["tasks"] == {("t1", "u1")}
    # 任务级 1 条 + 子任务级 1 条：只按 task_id 去重会丢掉执行血缘
    assert len(expected["task_payloads"]) == 2
    assert {p.get("subtask_id") for p in expected["task_payloads"]} == {None, "s1"}
    assert expected["truncated"] is False


@pytest.mark.asyncio
async def test_expected_payloads_source_switch(db, monkeypatch):
    monkeypatch.setattr(settings, "neo4j_reconcile_max_rows", 100)
    events = await graph_projection.expected_payloads(db, source="events")
    db_only = await graph_projection.expected_payloads(db, source="subtasks")
    assert events["concepts"]
    assert db_only["concepts"]
    assert events["counts"]["concept_from_db"] == 0
    assert db_only["counts"]["concept_events"] == 0


@pytest.mark.asyncio
async def test_expected_payloads_marks_truncation(db, monkeypatch):
    monkeypatch.setattr(settings, "neo4j_reconcile_max_rows", 1)
    expected = await graph_projection.expected_payloads(db)
    assert expected["truncated"] is True


# ─── 对账 / 补写 / 幂等 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_inspect_disabled_and_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_enabled", False)
    assert (await graph_projection.inspect(None))["status"] == "disabled"

    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    monkeypatch.setattr(extensions, "neo4j_available", lambda: False)
    unavailable = await graph_projection.inspect(None)
    assert unavailable["status"] == "unavailable"
    assert unavailable["ok"] is False


@pytest.mark.asyncio
async def test_inspect_reports_missing_and_orphans(db, monkeypatch):
    graph = _FakeGraph()
    graph.concepts.add(("agent:legacy", "u9"))
    graph.tasks.add(("t-old", "u9"))
    _patch_graph(monkeypatch, graph)

    state = await graph_projection.inspect(db)
    assert state["status"] == "degraded"
    assert state["expected"] == {"concepts": 1, "tasks": 1}
    assert state["missing"]["total"] == 2
    assert state["orphans"]["total"] == 2
    assert state["graph"]["concepts"] == 1  # 含非 agent 概念的总数


@pytest.mark.asyncio
async def test_inspect_consistent(db, monkeypatch):
    graph = _FakeGraph()
    graph.concepts.add(("agent:code_agent", "u1"))
    graph.tasks.add(("t1", "u1"))
    _patch_graph(monkeypatch, graph)

    state = await graph_projection.inspect(db)
    assert state["status"] == "consistent"
    assert state["ok"] is True
    assert state["missing"]["total"] == 0


@pytest.mark.asyncio
async def test_rebuild_repairs_and_is_idempotent(db, monkeypatch):
    graph = _FakeGraph()
    _patch_graph(monkeypatch, graph)

    writes = {"concept": 0, "task": 0}

    async def sync_concept(payload: dict) -> dict:
        writes["concept"] += 1
        graph.concepts.add((payload["concept_id"], payload["owner_id"]))
        return {"status": "ok"}

    async def sync_task(payload: dict) -> dict:
        writes["task"] += 1
        if payload.get("task_id") and payload.get("owner_id"):
            graph.tasks.add((payload["task_id"], payload["owner_id"]))
        return {"status": "ok"}

    result = await graph_projection.rebuild(
        db, verify=True, trigger="test", sync_concept=sync_concept, sync_task=sync_task
    )
    assert result["status"] == "ok"
    assert result["ok"] is True
    assert result["missing"]["total"] == 0
    assert result["idempotent"] is True
    assert result["written_ok"] == 3  # 1 概念 + 2 条任务/子任务 payload
    # 第二遍幂等验证会再写一次同一批
    assert writes == {"concept": 2, "task": 4}


@pytest.mark.asyncio
async def test_rebuild_degrades_when_writer_fails(db, monkeypatch):
    graph = _FakeGraph()
    _patch_graph(monkeypatch, graph)

    async def boom(payload: dict) -> dict:
        return {"status": "error", "error": "down"}

    result = await graph_projection.rebuild(
        db, verify=False, sync_concept=boom, sync_task=boom
    )
    assert result["status"] == "degraded"
    assert result["write_errors"] == 3
    assert result["missing"]["total"] == 2


@pytest.mark.asyncio
async def test_rebuild_empty_source_and_unavailable(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    async with Session() as empty:
        graph = _FakeGraph()
        _patch_graph(monkeypatch, graph)
        result = await graph_projection.rebuild(empty, verify=False)
        assert result["status"] == "empty_source"
        assert result["ok"] is True

    _patch_graph(monkeypatch, None)
    result = await graph_projection.rebuild(None, verify=False)
    assert result["status"] == "unavailable"
    await engine.dispose()


@pytest.mark.asyncio
async def test_auto_reconcile_skips_and_repairs(db, monkeypatch):
    graph = _FakeGraph()
    graph.concepts.add(("agent:code_agent", "u1"))
    graph.tasks.add(("t1", "u1"))
    _patch_graph(monkeypatch, graph)
    skip = await graph_projection.auto_reconcile(db)
    assert skip["repaired"] == 0
    assert skip["status"] == "consistent"

    graph.concepts.clear()
    graph.tasks.clear()
    fixed = await graph_projection.auto_reconcile(db, trigger="test")
    assert fixed["status"] == "ok"
    assert fixed["written_ok"] >= 1
    assert fixed["trigger"] == "test"


@pytest.mark.asyncio
async def test_reconcile_memory_roundtrip(monkeypatch):
    class _Redis:
        def __init__(self):
            self.data = {}

        async def set(self, key, value, ex=None):
            self.data[key] = value

        async def get(self, key):
            return self.data.get(key)

    redis = _Redis()

    async def fake_redis():
        return redis

    monkeypatch.setattr("app.core.redis_client.get_redis", fake_redis)
    await graph_projection._remember({"status": "ok", "missing": {"total": 0}})
    stored = await graph_projection.last_reconcile()
    assert stored["status"] == "ok"
    assert json.loads(redis.data[graph_projection.LAST_RECONCILE_KEY])["status"] == "ok"


@pytest.mark.asyncio
async def test_reconcile_memory_degrades(monkeypatch):
    class _Boom:
        async def set(self, *a, **k):
            raise RuntimeError("down")

        async def get(self, *a, **k):
            raise RuntimeError("down")

    async def fake_redis():
        return _Boom()

    monkeypatch.setattr("app.core.redis_client.get_redis", fake_redis)
    await graph_projection._remember({"status": "ok"})  # 不抛
    assert await graph_projection.last_reconcile() is None


# ─── /ops/graph 端点 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ops_graph_endpoint_permissions_and_payload(seed_users, monkeypatch):
    admin, _ = seed_users

    async def fake_inspect(db, **kwargs):
        return {"enabled": True, "status": "consistent", "ok": True, "missing": {"total": 0}}

    async def fake_last():
        return {"status": "ok"}

    monkeypatch.setattr(graph_projection, "inspect", fake_inspect)
    monkeypatch.setattr(graph_projection, "last_reconcile", fake_last)

    async with _client() as client:
        ok = await client.get("/api/v1/ops/graph", headers=_admin_headers(admin))
        assert ok.status_code == 200
        assert ok.json()["last_reconcile"]["status"] == "ok"

        denied = await client.get("/api/v1/ops/graph", headers=_user_headers())
        assert denied.status_code in (401, 403)


@pytest.mark.asyncio
async def test_ops_graph_rebuild_endpoint(seed_users, monkeypatch):
    admin, _ = seed_users
    calls = {"ontology": 0}

    async def fake_ontology():
        calls["ontology"] += 1
        return {"enabled": True, "concepts": 1}

    async def fake_rebuild(db, **kwargs):
        return {"status": "ok", "ok": True, "missing": {"total": 0}, "idempotent": True}

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    monkeypatch.setattr(
        "app.pro.extensions.rebuild_graph_projection", fake_ontology
    )
    monkeypatch.setattr(graph_projection, "rebuild", fake_rebuild)

    async with _client() as client:
        full = await client.post(
            "/api/v1/ops/graph/rebuild", headers=_admin_headers(admin)
        )
        assert full.status_code == 200
        body = full.json()
        assert body["ok"] is True
        assert body["ontology"]["concepts"] == 1
        assert calls["ontology"] == 1

        runtime_only = await client.post(
            "/api/v1/ops/graph/rebuild",
            params={"ontology": "false"},
            headers=_admin_headers(admin),
        )
        assert runtime_only.status_code == 200
        assert runtime_only.json()["ontology"] is None

        denied = await client.post(
            "/api/v1/ops/graph/rebuild", headers=_user_headers()
        )
        assert denied.status_code in (401, 403)
