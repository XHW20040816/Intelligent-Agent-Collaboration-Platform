"""Kafka task 事件 → Neo4j 执行图，以及图上下文进入意图解析。"""
from types import SimpleNamespace

import pytest

from app.core import knowledge_base
from app.pro import extensions
from app.workers import neo4j_worker


class _FakeTx:
    def __init__(self):
        self.queries = []

    async def run(self, query, **params):
        self.queries.append((query, params))


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)
        self._it = None

    def __aiter__(self):
        self._it = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None


class _FakeSession:
    def __init__(self, driver):
        self.driver = driver

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute_write(self, fn):
        await fn(self.driver.tx)

    async def run(self, query, **params):
        self.driver.queries.append((query, params))
        return _FakeResult(self.driver.rows)


class _FakeDriver:
    def __init__(self, rows=None):
        self.tx = _FakeTx()
        self.queries = []
        self.rows = rows or []

    def session(self):
        return _FakeSession(self)


@pytest.fixture
def fake_neo4j(monkeypatch):
    driver = _FakeDriver()
    monkeypatch.setattr(extensions.settings, "neo4j_enabled", True)
    monkeypatch.setattr(extensions, "neo4j_available", lambda: True)
    monkeypatch.setattr(extensions, "_get_driver", lambda: driver)
    return driver


@pytest.mark.asyncio
async def test_sync_task_event_projects_task_subtask_agent_and_files(fake_neo4j):
    result = await extensions.sync_task_event(
        {
            "task_id": "t-1",
            "owner_id": "u-1",
            "status": "running",
            "runtime_profile": "pro",
            "engine_version": "pro-langgraph-v1",
            "subtask_id": "s-1",
            "node_id": "n1",
            "agent_type": "code_agent",
            "files": ["app/main.py"],
            "occurred_at": "2026-12-09T00:00:00Z",
        }
    )

    assert result["status"] == "ok"
    queries = " ".join(q for q, _ in fake_neo4j.tx.queries)
    assert "MERGE (t:Task" in queries
    assert "HAS_SUBTASK" in queries
    assert "EXECUTED_BY" in queries
    assert "TOUCHED" in queries
    file_query = next(params for q, params in fake_neo4j.tx.queries if "TOUCHED" in q)
    assert file_query["files"] == ["app/main.py"]
    assert file_query["owner_id"] == "u-1"


@pytest.mark.asyncio
async def test_sync_task_event_rejects_missing_owner(monkeypatch):
    monkeypatch.setattr(extensions.settings, "neo4j_enabled", True)
    monkeypatch.setattr(extensions, "neo4j_available", lambda: True)

    result = await extensions.sync_task_event({"task_id": "t-1", "status": "running"})

    assert result["status"] == "skipped"
    assert "owner" in result["reason"]


@pytest.mark.asyncio
async def test_graph_context_is_owner_scoped(monkeypatch):
    driver = _FakeDriver(
        rows=[
            {
                "concept_id": "c-1",
                "name": "登录",
                "articles": ["登录设计"],
                "evidence_count": 2,
            }
        ]
    )
    monkeypatch.setattr(extensions.settings, "neo4j_enabled", True)
    monkeypatch.setattr(extensions, "neo4j_available", lambda: True)
    monkeypatch.setattr(extensions, "_get_driver", lambda: driver)

    result = await extensions.graph_context_for_concepts(["c-1"], owner_id="u-1")

    assert result["enabled"] is True
    assert result["concepts"][0]["name"] == "登录"
    query, params = driver.queries[0]
    assert "c.owner_id = $owner_id" in query
    assert params["owner_id"] == "u-1"
    assert params["concept_ids"] == ["c-1"]


@pytest.mark.asyncio
async def test_neo4j_worker_dispatches_task_topic(monkeypatch):
    calls = []

    async def fake_sync(payload):
        calls.append(payload)
        return {"status": "ok"}

    monkeypatch.setattr(neo4j_worker, "sync_task_event", fake_sync)

    await neo4j_worker._handle_task(
        {
            "payload": {
                "task_id": "t-1",
                "owner_id": "u-1",
                "status": "running",
                "runtime_profile": "pro",
            }
        }
    )
    await neo4j_worker._handle_task(
        {"payload": {"task_id": "t-2", "owner_id": "u-1", "runtime_profile": "flash"}}
    )

    assert len(calls) == 1
    assert calls[0]["task_id"] == "t-1"


@pytest.mark.asyncio
async def test_intent_context_includes_graph_layer(monkeypatch):
    async def fake_query(user_input, db, top_k=5, owner_id=None, scope=None):
        return {
            "concepts": [{"id": "c-1", "name": "登录"}],
            "articles": [],
            "evidence": [],
        }

    async def fake_graph(concept_ids, owner_id=None, limit=5):
        return {
            "enabled": True,
            "concepts": [
                {
                    "concept_id": "c-1",
                    "name": "登录",
                    "articles": ["登录设计"],
                    "evidence_count": 2,
                }
            ],
        }

    monkeypatch.setattr(knowledge_base, "query", fake_query)
    monkeypatch.setattr(extensions, "graph_context_for_concepts", fake_graph)

    context = await knowledge_base.get_context_for_intent(
        "实现登录接口", db=None, owner_id="u-1"
    )

    assert "图关联知识 (Neo4j)" in context
    assert "关联文章 1 篇 / 证据 2 条" in context


@pytest.mark.asyncio
async def test_task_event_payload_carries_files_and_owner(monkeypatch):
    from app.pro import graph as pro_graph

    captured = {}
    monkeypatch.setattr(
        pro_graph.outbox,
        "enqueue",
        lambda db, **kwargs: captured.update(kwargs),
    )
    task = SimpleNamespace(
        id="t-1",
        owner_id="u-1",
        execution_id="e-1",
        engine_version="pro-langgraph-v1",
        state_version=0,
        trace_id="trace-1",
    )
    subtask = SimpleNamespace(
        id="s-1",
        node_id="n1",
        description="实现登录",
        input_data={"agent_type": "code_agent", "files": ["app/main.py"]},
    )

    await pro_graph._write_task_event(
        None, task, "running", event_type="subtask.status_changed", subtask=subtask
    )

    payload = captured["payload"]
    assert payload["owner_id"] == "u-1"
    assert payload["files"] == ["app/main.py"]
    assert payload["subtask_id"] == "s-1"
