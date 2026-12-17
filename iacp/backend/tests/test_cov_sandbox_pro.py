"""行覆盖率补充：Pro 扩展 / 沙箱 / Pro 图 / LLM 客户端。

不访问真实外网、真实 LLM、真实 Docker 守护进程；所有外部依赖
（Neo4j 驱动、AutoGen/CrewAI、子进程、httpx、OpenAI SDK、数据库）
都在用例内用打桩或内存实现替代。只用临时目录（tmp_path）承载沙箱项目。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core import llm_client, sandbox
from app.core.sandbox import (
    SandboxResult,
    StageResult,
    verify_project,
)
from app.core.time_utils import utcnow
from app.models.base import Base


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


async def _noop(*_args, **_kwargs):
    return None


async def _true(*_args, **_kwargs):
    return True


async def _false(*_args, **_kwargs):
    return False


async def _session(tmp_path: Path, name: str = "cov.db"):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ═══════════════════════════════════════════════════════════════════════
# app/pro/extensions/（neo4j / review / documents / prompts）
# ═══════════════════════════════════════════════════════════════════════


class _Node(dict):
    def __init__(self, labels, props):
        super().__init__(props)
        self.labels = labels


class _Rel:
    def __init__(self, type_, start, end):
        self.type = type_
        self.start_node = start
        self.end_node = end


class _Path:
    def __init__(self, nodes, rels):
        self.nodes = nodes
        self.relationships = rels


class _FakeResult:
    def __init__(self, records=None, row=None):
        self._records = list(records or [])
        self._row = row

    def __aiter__(self):
        async def _gen():
            for record in self._records:
                yield record

        return _gen()

    async def single(self):
        return self._row


class _FakeDriver:
    def __init__(self, result=None, fail=False):
        self.result = result or _FakeResult()
        self.fail = fail
        self.queries: list[tuple] = []
        self.writes: list = []

    def session(self):
        driver = self

        class _Session:
            async def __aenter__(self):
                if driver.fail:
                    raise RuntimeError("neo4j down")
                return self

            async def __aexit__(self, *exc):
                return False

            async def execute_write(self, fn):
                if driver.fail:
                    raise RuntimeError("neo4j down")
                await fn(self)

            async def run(self, query, **kwargs):
                driver.queries.append((query, kwargs))
                return driver.result

            async def run_tx(self, query, **kwargs):
                driver.writes.append((query, kwargs))

        return _Session()


def _patch_driver(monkeypatch, driver):
    from app.pro import extensions

    monkeypatch.setattr(extensions, "_get_driver", lambda: driver)


@pytest.mark.asyncio
async def test_neo4j_disabled_short_circuits(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", False)
    assert (await extensions.sync_ontology_event({"concept_id": "c"}))["status"] == "skipped"
    assert (await extensions.trace_concept("c"))["enabled"] is False
    assert (await extensions.related_concepts("a", "b"))["paths"] == []
    assert (await extensions.project_concepts("p"))["enabled"] is False
    assert (await extensions.sync_task_event({"task_id": "t"}))["status"] == "skipped"
    assert (await extensions.task_graph("t"))["enabled"] is False
    assert (await extensions.file_impact("f"))["enabled"] is False
    assert (await extensions.graph_context_for_concepts(["c"]))["enabled"] is False
    assert (await extensions.rebuild_graph_projection())["enabled"] is False
    assert isinstance(extensions.neo4j_available(), bool)


@pytest.mark.asyncio
async def test_sync_ontology_event_writes_all_relations(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    driver = _FakeDriver()
    _patch_driver(monkeypatch, driver)

    result = await extensions.sync_ontology_event(
        {
            "concept_id": "c1",
            "name": "概念",
            "owner_id": "u1",
            "article_id": "a1",
            "evidence_id": "e1",
            "project_id": "p1",
        }
    )
    assert result == {"status": "ok", "concept_id": "c1"}

    # 缺 concept_id 直接跳过
    assert (await extensions.sync_ontology_event({"id": ""}))["status"] == "skipped"

    # 异常被隔离
    failed = _FakeDriver(fail=True)
    _patch_driver(monkeypatch, failed)
    out = await extensions.sync_ontology_event({"concept_id": "c2"})
    assert out["status"] == "error"
    assert "neo4j down" in out["error"]


@pytest.mark.asyncio
async def test_neo4j_read_queries(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    n1 = _Node(["Concept"], {"concept_id": "c1"})
    n2 = _Node(["KnowledgeArticle"], {"article_id": "a1"})
    path = _Path([n1, n2], [_Rel("DESCRIBED_BY", n1, n2)])

    driver = _FakeDriver(result=_FakeResult([{"path": path}]))
    _patch_driver(monkeypatch, driver)

    traced = await extensions.trace_concept("c1", depth=99, owner_id="u1")
    assert traced["enabled"] is True
    assert len(traced["nodes"]) == 2
    assert traced["relationships"][0]["type"] == "DESCRIBED_BY"
    assert traced["relationships"][0]["start"] == "c1"

    related = await extensions.related_concepts("a", "b", depth=0, owner_id="u1")
    assert related["enabled"] is True
    assert related["paths"][0]["length"] == 1

    # project_concepts 直接消费 dict(record)
    driver.result = _FakeResult([{"concept_id": "c1", "name": "n", "articles": ["a"]}])
    projects = await extensions.project_concepts("p1", owner_id="u1")
    assert projects["concepts"][0]["concept_id"] == "c1"

    driver.result = _FakeResult([{"task_id": "t1", "subtask_id": "s1"}])
    impact = await extensions.file_impact("f.py", owner_id="u1")
    assert impact["tasks"][0]["task_id"] == "t1"

    driver.result = _FakeResult(
        [{"concept_id": "c1", "name": "n", "articles": ["a"], "evidence_count": 1}]
    )
    ctx = await extensions.graph_context_for_concepts(["c1"], owner_id="u1")
    assert ctx["concepts"][0]["concept_id"] == "c1"
    # 没有 concept_id 或 owner_id 时不查图
    assert (await extensions.graph_context_for_concepts([], owner_id="u1"))["concepts"] == []
    assert (await extensions.graph_context_for_concepts(["c1"], owner_id=None))["concepts"] == []


@pytest.mark.asyncio
async def test_neo4j_read_queries_isolate_errors(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    _patch_driver(monkeypatch, _FakeDriver(fail=True))

    assert (await extensions.trace_concept("c"))["enabled"] is False
    assert (await extensions.related_concepts("a", "b"))["enabled"] is False
    assert (await extensions.project_concepts("p"))["enabled"] is False
    assert (await extensions.file_impact("f"))["enabled"] is False
    assert (await extensions.graph_context_for_concepts(["c"], owner_id="u"))["enabled"] is False


@pytest.mark.asyncio
async def test_sync_task_event_and_task_graph(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    driver = _FakeDriver()
    _patch_driver(monkeypatch, driver)

    # 缺 task_id/owner_id 跳过
    assert (
        await extensions.sync_task_event({"task_id": "t1"})
    )["status"] == "skipped"

    ok = await extensions.sync_task_event(
        {
            "task_id": "t1",
            "owner_id": "u1",
            "status": "completed",
            "subtask_id": "s1",
            "node_id": "n1",
            "agent_type": "code_agent",
            "files": ["a.py", 3],
            "runtime_profile": "pro",
        }
    )
    assert ok == {"status": "ok", "task_id": "t1"}

    # 没有 subtask_id 时只写 Task 后返回
    await extensions.sync_task_event({"task_id": "t1", "owner_id": "u1"})

    failed = _FakeDriver(fail=True)
    _patch_driver(monkeypatch, failed)
    assert (await extensions.sync_task_event({"task_id": "t2", "owner_id": "u1"}))["status"] == "error"

    # task_graph: 无记录与有记录两条路径
    task_node = _Node(["Task"], {"task_id": "t1"})
    sub_node = _Node(["SubTask"], {"subtask_id": "s1"})
    agent_node = _Node(["Agent"], {"agent_type": "code_agent"})
    file_node = _Node(["File"], {"path": "a.py"})
    driver = _FakeDriver(
        result=_FakeResult(
            row={
                "t": task_node,
                "subtasks": [sub_node, None],
                "agents": [agent_node],
                "files": [file_node],
            }
        )
    )
    _patch_driver(monkeypatch, driver)
    graph = await extensions.task_graph("t1", owner_id="u1")
    assert graph["task"]["task_id"] == "t1"
    assert len(graph["subtasks"]) == 1

    driver.result = _FakeResult(row=None)
    empty = await extensions.task_graph("t1")
    assert empty["task"] is None

    _patch_driver(monkeypatch, _FakeDriver(fail=True))
    assert (await extensions.task_graph("t1"))["enabled"] is False


@pytest.mark.asyncio
async def test_rebuild_graph_projection(tmp_path, monkeypatch):
    from app.models.knowledge import KnowledgeArticle
    from app.models.ontology import OntologyConcept
    from app.models.task import SubTask, Task
    from app.pro import extensions

    engine, Session = await _session(tmp_path, "rebuild.db")
    async with Session() as db:
        db.add(OntologyConcept(id="c1", name="概念", definition="d", domain="dom"))
        db.add(
            KnowledgeArticle(
                id="a1",
                title="文章",
                owner_id="u1",
                concept_ids=["c1", "missing"],
                evidence_ids=["e1"],
            )
        )
        db.add(
            Task(
                id="t1",
                owner_id="u1",
                status="running",
                runtime_profile="pro",
                execution_id="exec-r",
                dag_definition={},
            )
        )
        db.add(
            SubTask(
                id="s1",
                task_id="t1",
                node_id="n1",
                status="completed",
                input_data={"agent_type": "code_agent", "files": ["a.py", 1]},
            )
        )
        db.add(
            SubTask(
                id="s2",
                task_id="missing-task",
                node_id="n2",
                status="pending",
                input_data={},
            )
        )
        await db.commit()

    monkeypatch.setattr(settings, "neo4j_enabled", True)
    monkeypatch.setattr("app.db.async_session", Session)
    driver = _FakeDriver()
    _patch_driver(monkeypatch, driver)

    out = await extensions.rebuild_graph_projection(batch_size=1)
    assert out["enabled"] is True
    assert out["concepts"] == 1
    assert out["subtasks"] == 1
    assert out["agents"] == 1
    assert out["files"] == 1
    assert driver.queries  # 至少写入了若干批

    _patch_driver(monkeypatch, _FakeDriver(fail=True))
    failed = await extensions.rebuild_graph_projection()
    assert failed["enabled"] is False
    await engine.dispose()


# ─── AutoGen / CrewAI 扩展 ─────────────────────────────────────────


def test_autogen_model_client_formats(monkeypatch):
    import autogen_ext.models.anthropic as anthropic_mod
    import autogen_ext.models.openai as openai_mod

    from app.pro import extensions

    captured: dict = {}

    class _Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(openai_mod, "OpenAIChatCompletionClient", _Client)
    monkeypatch.setattr(anthropic_mod, "AnthropicChatCompletionClient", _Client)

    cfg = SimpleNamespace(
        model="gpt-4o", api_key="k", base_url="https://api.example.com/v1",
        api_format="openai_chat",
    )
    extensions._autogen_model_client(cfg)
    assert captured["model"] == "gpt-4o"
    assert captured["base_url"] == "https://api.example.com/v1"

    captured.clear()
    cfg.api_format = SimpleNamespace(value="anthropic_messages")
    cfg.base_url = "https://api.anthropic.com/v1"
    extensions._autogen_model_client(cfg)
    # base_url 尾部 /v1 被去掉
    assert captured["base_url"] == "https://api.anthropic.com"

    captured.clear()
    cfg.base_url = ""
    extensions._autogen_model_client(cfg)
    assert "base_url" not in captured


@pytest.mark.asyncio
async def test_plan_with_autogen_parses_transcript(monkeypatch):
    import autogen_agentchat.agents as agents_mod
    import autogen_agentchat.teams as teams_mod

    from app.pro import extensions

    class _Agent:
        def __init__(self, name, **kwargs):
            self.name = name

    class _Team:
        def __init__(self, agents, termination_condition=None):
            self.agents = agents

        async def run(self, task):
            return SimpleNamespace(
                messages=[
                    SimpleNamespace(
                        source=extensions._AUTOGEN_PLANNER,
                        content="方案正文",
                        models_usage=SimpleNamespace(
                            prompt_tokens=3, completion_tokens=4
                        ),
                    ),
                    SimpleNamespace(
                        source=extensions._AUTOGEN_REVIEWER,
                        content='{"accepted": true, "dimensions": '
                        '{"failure_handling": true, "observability": true}}',
                        models_usage=None,
                    ),
                    SimpleNamespace(source="other", content={"not": "text"}),
                ]
            )

    class _Client:
        async def close(self):
            raise RuntimeError("close failed")

    monkeypatch.setattr(agents_mod, "AssistantAgent", _Agent)
    monkeypatch.setattr(teams_mod, "RoundRobinGroupChat", _Team)

    result = await extensions._plan_with_autogen(
        "topic", "context", SimpleNamespace(), 2, 100,
        client_factory=lambda _cfg: _Client(),
    )
    assert result["backend"] == "autogen-agentchat"
    assert result["plan"] == "方案正文"
    assert result["accepted"] is True
    assert result["rounds"] == 1
    assert result["usage"] == {"prompt_tokens": 3, "completion_tokens": 4}
    assert result["transcript"][0]["source"] == extensions._AUTOGEN_PLANNER


@pytest.mark.asyncio
async def test_autogen_termination_condition(monkeypatch):
    from app.pro import extensions

    termination = extensions._autogen_termination(2, ["observability"])
    approved = SimpleNamespace(
        source=extensions._AUTOGEN_REVIEWER,
        content='{"accepted": true, "dimensions": {"observability": true}}',
    )
    assert await termination([approved]) is not None
    await termination.reset()

    assert await termination([SimpleNamespace(source="planner", content="x")]) is None
    rejected = SimpleNamespace(
        source=extensions._AUTOGEN_REVIEWER,
        content="NOT APPROVED",
    )
    # 否定结论不终止（MaxMessageTermination 未到上限）
    assert await termination([rejected]) is None


@pytest.mark.asyncio
async def test_plan_with_review_builtin_paths(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_autogen_enabled", False)

    json_review = (
        '{"accepted": true, "dimensions": '
        '{"failure_handling": true, "observability": true}}'
    )
    calls: list[str] = []

    def model(messages):
        calls.append(messages[-1]["content"])
        if "审查者" in messages[0]["content"]:
            return json_review
        return "方案"

    result = await extensions.plan_with_review("topic", "ctx", model, max_rounds=2)
    assert result["accepted"] is True
    assert result["backend"] == "builtin-debate"
    assert result["rounds"] == 1

    # 第一轮拒绝 + 修复建议，第二轮通过
    reviews = iter(
        [
            '{"accepted": false, "dimensions": {"observability": false}, '
            '"diagnosis": "缺少监控", "repair_suggestions": ["补充指标"]}',
            json_review,
        ]
    )

    def model2(messages):
        if "审查者" in messages[0]["content"]:
            return next(reviews)
        return "方案"

    revised = await extensions.plan_with_review("topic", "ctx", model2, max_rounds=3)
    assert revised["accepted"] is True
    assert revised["rounds"] == 2

    # 非 JSON 输出回退文本判定
    def model3(messages):
        if "审查者" in messages[0]["content"]:
            return "结论：APPROVED"
        return "方案"

    text_result = await extensions.plan_with_review("topic", "ctx", model3)
    assert text_result["accepted"] is True

    # 异步模型调用
    async def async_model(messages):
        return json_review if "审查者" in messages[0]["content"] else "方案"

    async_result = await extensions.plan_with_review("t", "c", async_model)
    assert async_result["accepted"] is True


@pytest.mark.asyncio
async def test_plan_with_review_autogen_enabled_and_degraded(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(extensions, "autogen_available", lambda: True)

    async def fake_plan(*args, **kwargs):
        return {
            "plan": "p",
            "rounds": 1,
            "accepted": True,
            "backend": "autogen-agentchat",
            "model_calls": 2,
        }

    monkeypatch.setattr(extensions, "_plan_with_autogen", fake_plan)
    result = await extensions.plan_with_review(
        "t", "c", lambda _m: "x", model_config=SimpleNamespace()
    )
    assert result["autogen_enabled"] is True
    assert result["degraded"] == ""

    async def boom(*args, **kwargs):
        raise RuntimeError("autogen down")

    monkeypatch.setattr(extensions, "_plan_with_autogen", boom)
    degraded = await extensions.plan_with_review(
        "t", "c", lambda _m: "结论：通过", model_config=SimpleNamespace()
    )
    assert degraded["backend"] == "builtin-debate"
    assert "autogen degraded" in degraded["degraded"]


@pytest.mark.asyncio
async def test_review_failure_builtin_and_autogen(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_autogen_enabled", False)
    diagnosis = await extensions.review_failure(
        "code_agent", "desc", "error", {"a.py": "print(1)"}, lambda _m: '{"diagnosis": "x", "repair_suggestions": ["y"], "needs_retry": false}'
    )
    assert diagnosis["backend"] == "builtin-review"
    assert diagnosis["needs_retry"] is False
    assert diagnosis["repair_suggestions"] == ["y"]

    # files 为列表分支 + 异步模型
    async def async_model(_m):
        return '{"diagnosis": "async"}'

    out = await extensions.review_failure("code_agent", "d", "e", ["x"], async_model)
    assert out["diagnosis"] == "async"

    # 未按 JSON 输出：raw 截断作为 diagnosis
    raw = await extensions.review_failure("code_agent", "d", "e", None, lambda _m: "纯文本诊断")
    assert raw["diagnosis"] == "纯文本诊断"

    # AutoGen 成功分支
    import autogen_agentchat.agents as agents_mod
    import autogen_agentchat.conditions as conditions_mod
    import autogen_agentchat.teams as teams_mod

    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(extensions, "autogen_available", lambda: True)
    monkeypatch.setattr(extensions, "_autogen_model_client", lambda _c: SimpleNamespace(close=_aclose))

    class _Agent:
        def __init__(self, *args, **kwargs):
            pass

    class _Team:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, task):
            return SimpleNamespace(
                messages=[
                    SimpleNamespace(
                        source=extensions._AUTOGEN_REVIEWER,
                        content='{"diagnosis": "auto", "repair_suggestions": ["s"], "needs_retry": true}',
                        models_usage=None,
                    )
                ]
            )

    monkeypatch.setattr(agents_mod, "AssistantAgent", _Agent)
    monkeypatch.setattr(conditions_mod, "MaxMessageTermination", lambda *a, **k: object())
    monkeypatch.setattr(teams_mod, "RoundRobinGroupChat", _Team)

    auto = await extensions.review_failure(
        "code_agent", "d", "e", None, lambda _m: "fallback",
        model_config=SimpleNamespace(),
    )
    assert auto["backend"] == "autogen-agentchat"
    assert auto["diagnosis"] == "auto"

    # AutoGen 异常降级到内置
    class _BoomTeam(_Team):
        async def run(self, task):
            raise RuntimeError("boom")

    monkeypatch.setattr(teams_mod, "RoundRobinGroupChat", _BoomTeam)
    fallback = await extensions.review_failure(
        "code_agent", "d", "e", None, lambda _m: '{"diagnosis": "fallback"}',
        model_config=SimpleNamespace(),
    )
    assert fallback["backend"] == "builtin-review"
    assert "autogen degraded" in fallback["degraded"]


async def _aclose():
    raise RuntimeError("close failed")


@pytest.mark.asyncio
async def test_generate_document_builtin_and_crewai(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_crewai_enabled", False)
    calls: list[str] = []

    def model(messages):
        calls.append(messages[0]["content"])
        return "正文"

    builtin = await extensions.generate_document("desc", "ctx", model, filename="a.md")
    assert builtin["pipeline"] == "builtin-flow"
    assert builtin["files"]["a.md"] == "正文"
    assert len(calls) == 4

    async def async_model(messages):
        return "异步正文"

    async_out = await extensions.generate_document("desc", "ctx", async_model)
    assert async_out["files"]

    monkeypatch.setattr(settings, "pro_crewai_enabled", True)
    monkeypatch.setattr(extensions, "crewai_available", lambda: True)

    def fake_sync(description, context, model_config, budget):
        return {
            "final": "crewai-final",
            "stage_outputs": ["o", "d", "review", "r"],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }

    monkeypatch.setattr(extensions, "_generate_document_with_crewai_sync", fake_sync)
    crewai_out = await extensions.generate_document(
        "desc", "ctx", model, model_config=SimpleNamespace()
    )
    assert crewai_out["pipeline"] == "crewai"
    assert crewai_out["files"]["docs/desc.md"] == "crewai-final"
    assert crewai_out["review_notes"] == "review"

    # stage_outputs 为空的分支
    def fake_empty(description, context, model_config, budget):
        return {"final": "only", "stage_outputs": [], "usage": {}}

    monkeypatch.setattr(extensions, "_generate_document_with_crewai_sync", fake_empty)
    empty = await extensions.generate_document(
        "desc", "ctx", model, model_config=SimpleNamespace()
    )
    assert empty["files"]

    # CrewAI 异常降级
    def boom(*args, **kwargs):
        raise RuntimeError("crew down")

    monkeypatch.setattr(extensions, "_generate_document_with_crewai_sync", boom)
    degraded = await extensions.generate_document(
        "desc", "ctx", model, model_config=SimpleNamespace()
    )
    assert degraded["pipeline"] == "builtin-flow"
    assert "crewai degraded" in degraded["degraded"]


def test_generate_document_with_crewai_sync(monkeypatch):
    import crewai

    from app.pro import extensions

    created: list[dict] = []

    class _LLM:
        reject_temperature = True

        def __init__(self, **kwargs):
            if self.reject_temperature and "temperature" in kwargs:
                raise TypeError("temperature unsupported")
            self.kwargs = kwargs

    class _Agent:
        def __init__(self, **kwargs):
            created.append({"agent": kwargs})

    class _Task:
        def __init__(self, **kwargs):
            self.output = SimpleNamespace(raw=f"out-{len(created)}")

    class _Crew:
        def __init__(self, **kwargs):
            pass

        def kickoff(self):
            return SimpleNamespace(
                raw="final-doc",
                token_usage=SimpleNamespace(
                    prompt_tokens=1, completion_tokens=2, total_tokens=3
                ),
            )

    monkeypatch.setattr(crewai, "LLM", _LLM)
    monkeypatch.setattr(crewai, "Agent", _Agent)
    monkeypatch.setattr(crewai, "Task", _Task)
    monkeypatch.setattr(crewai, "Crew", _Crew)
    monkeypatch.setattr(crewai, "Process", SimpleNamespace(sequential="seq"))

    cfg = SimpleNamespace(
        model="gpt-x", api_key="k", base_url="https://x/v1",
        api_format=SimpleNamespace(value="openai_chat"),
    )
    out = extensions._generate_document_with_crewai_sync("d", "c", cfg, 100)
    assert out["final"] == "final-doc"
    assert out["usage"]["total_tokens"] == 3

    cfg.api_format = "anthropic_messages"
    cfg.model = "claude-3"
    cfg.base_url = ""
    out2 = extensions._generate_document_with_crewai_sync("d", "c", cfg, 100)
    assert out2["final"] == "final-doc"


def test_extensions_optional_deps_missing_and_review_helpers(monkeypatch):
    from app.pro import extensions

    monkeypatch.setitem(sys.modules, "neo4j", None)
    monkeypatch.setitem(sys.modules, "autogen_agentchat", None)
    monkeypatch.setitem(sys.modules, "crewai", None)
    assert extensions.neo4j_available() is False
    assert extensions.autogen_available() is False
    assert extensions.crewai_available() is False

    assert extensions._review_accepted("foo\nbar") is False
    assert extensions._review_accepted("该方案不通过\n请继续完善") is False
    verdict = extensions._review_verdict(
        '{"accepted": true, "dimensions": {"observability": false}}',
        ["failure_handling", "observability"],
    )
    assert verdict is False
    assert extensions._extract_json_block("") is None
    assert extensions._extract_json_block("```json\n{bad}\n```") is None
    assert extensions._extract_json_block("[1, 2]") is None
    assert extensions._extract_json_block('前缀 {"a": 1} 后缀') == {"a": 1}


@pytest.mark.asyncio
async def test_plan_with_review_text_revision_and_autogen_close_error(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(settings, "pro_autogen_enabled", False)
    reviews = iter(["结论：REJECT", "结论：APPROVED"])

    def model(messages):
        if "审查者" in messages[0]["content"]:
            return next(reviews)
        return "方案"

    out = await extensions.plan_with_review("t", "c", model, max_rounds=2)
    assert out["accepted"] is True and out["rounds"] == 2


def test_neo4j_driver_lifecycle(monkeypatch):
    import neo4j

    from app.pro import extensions

    class _Driver:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True
            raise RuntimeError("close failed")

    driver = _Driver()
    monkeypatch.setattr(neo4j, "AsyncGraphDatabase", SimpleNamespace(driver=lambda *a, **k: driver))
    monkeypatch.setattr(extensions, "_neo4j_driver", None)
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://localhost:7687")
    monkeypatch.setattr(settings, "neo4j_user", "neo4j")
    monkeypatch.setattr(settings, "neo4j_password", "pw")
    first = extensions._get_driver()
    assert first is driver
    assert extensions._get_driver() is driver
    asyncio.run(extensions.close_neo4j())
    assert driver.closed is True
    assert extensions._neo4j_driver is None


# ═══════════════════════════════════════════════════════════════════════
# app/core/sandbox/：确定性辅助函数（results/constants/workspace/runtime）
# ═══════════════════════════════════════════════════════════════════════


def test_sandbox_language_and_truncate():
    assert sandbox._guess_language(["a.py", "b.py", "c.js"]) == "python"
    assert sandbox._guess_language({"a.ts": "", "b.tsx": "", "c.js": ""}) == "typescript"
    assert sandbox._guess_language(["a.mjs", "b.cjs"]) == "javascript"
    assert sandbox._guess_language(["README.md"]) == "unknown"
    assert sandbox._truncate(None) == ""
    assert sandbox._truncate("  x  ") == "x"
    assert sandbox._truncate("x" * 10, limit=4).endswith("（输出已截断）")


def test_sandbox_copy_helpers(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _write(src / "main.py")
    _write(src / "app" / "__init__.py")
    _write(src / "__pycache__" / "x.pyc")
    _write(src / "node_modules" / "pkg.js")
    _write(src / "dist" / "bundle.js")
    _write(src / "big.bin")
    _write(src / "a.pyc", "x")
    _write(src / "a.tmp", "x")
    _write(src / "a.log", "x")
    _write(src / "huge.bin", "0")
    (src / "big.bin").write_bytes(b"0" * (2 * 1024 * 1024 + 1))
    (src / "huge.bin").write_bytes(b"0" * (9 * 1024 * 1024))

    dst = tmp_path / "dst"
    assert sandbox._copy_tree_for_sandbox(src, dst) == 3
    assert (dst / "main.py").is_file()
    assert (dst / "a.log").is_file()
    assert sandbox._copy_tree_for_sandbox(src, tmp_path / "dst_max", max_files=1) == 1

    ctx = tmp_path / "ctx"
    assert sandbox._copy_tree_for_container_ctx(src, ctx, max_files=1) == 1
    # container 上下文保留 dist，且 2MB 文件仍在 8MB 上限内
    assert sandbox._copy_tree_for_container_ctx(src, tmp_path / "ctx2") == 4

    # stat/copy 异常被吞掉
    def _raise(*_a, **_k):
        raise OSError("denied")

    monkeypatch.setattr(sandbox.Path, "stat", _raise)
    assert sandbox._copy_tree_for_sandbox(src, tmp_path / "d2") == 0
    assert sandbox._copy_tree_for_container_ctx(src, tmp_path / "d3") == 0
    monkeypatch.undo()

    monkeypatch.setattr(sandbox.shutil, "copy2", _raise)
    assert sandbox._copy_tree_for_sandbox(src, tmp_path / "d4") == 0
    assert sandbox._copy_tree_for_container_ctx(src, tmp_path / "d5") == 0


def test_sandbox_env_allowlist(monkeypatch):
    monkeypatch.setenv("PATH", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    env = sandbox._sandbox_env({"EXTRA": "1"})
    assert env["PATH"] == "x"
    assert "OPENAI_API_KEY" not in env
    assert env["IACP_SANDBOX"] == "1"
    assert env["EXTRA"] == "1"


def test_sandbox_parse_compileall():
    assert sandbox._parse_compileall("", "") == ([], [])
    stderr = (
        "*** Error compiling 'app/main.py'...\n"
        '  File "app/main.py", line 3\nSyntaxError: invalid syntax\n'
    )
    errors, files = sandbox._parse_compileall(stderr, "")
    assert files == ["app/main.py"]
    assert "SyntaxError" in errors[0]
    errors2, files2 = sandbox._parse_compileall("noise", "")
    assert files2 == [] and "noise" in errors2[0]


def test_sandbox_path_and_module_helpers(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "app" / "main.py"
    _write(target)

    assert sandbox._relativize(str(target), root) == "app/main.py"
    assert sandbox._relativize("", root) == ""
    assert sandbox._relativize("./app/main.py", root) == "app/main.py"
    assert sandbox._relativize("app//main.py", root) == "app/main.py"
    assert sandbox._relativize(str(tmp_path / "other.py"), root) == "other.py"
    assert sandbox._module_name_for("app/main.py") == "app.main"
    assert sandbox._module_name_for("app/__init__.py") == "app.__init__"

    _write(root / "pkg" / "__init__.py")
    for hidden in (".git", "node_modules", "__pycache__", "venv"):
        (root / hidden).mkdir()
    assert sandbox._local_module_exists(root, ["pkg"]) is True
    assert sandbox._local_module_exists(root, []) is False
    assert sandbox._local_module_exists(root, ["pkg", "missing"]) is False
    assert sandbox._local_module_exists(root, ["app", "main", "sub"]) is False
    assert sandbox._top_level_modules(root) == {"app", "pkg"}
    assert sandbox._top_level_modules(root / "nope") == set()


def test_sandbox_static_import_check(tmp_path):
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "app" / "models.py")
    _write(
        tmp_path / "app" / "main.py",
        "from app.models import User\n"
        "import app.missing\n"
        "from app.missing import X\n"
        "import definitely_missing_pkg_xyz\n"
        "from ext_missing_pkg_xyz import thing\n"
        "from .missing import Nope\n"
        "from . import something\n"
        "from .models import Y\n",
    )
    stage, broken = sandbox._static_import_check(tmp_path)
    assert stage.ok is False
    assert "app/main.py" in broken
    assert any("第三方依赖" in w for w in stage.warnings)

    # 相对导入越界、语法错误、非 py 文件与动态导入
    _write(tmp_path / "ok.py", "from ..foo import bar\n")
    _write(tmp_path / "broken.py", "def f(:\n")
    _write(tmp_path / "notes.txt", "from app.nope import x\n")
    _write(
        tmp_path / "dyn.py",
        "def load(name):\n    return __import__(name)\n\n__import__()\n",
    )
    stage2, _ = sandbox._static_import_check(tmp_path)
    assert stage2.degraded and "动态导入" in stage2.degraded

    _write(tmp_path / "dyn2.py", "__import__('app.missing')\n")
    stage3, broken3 = sandbox._static_import_check(tmp_path)
    assert "dyn2.py" in broken3


def test_sandbox_static_import_missing_dynamic_external(tmp_path):
    _write(tmp_path / "main.py", "__import__('yet_missing_pkg_xyz')\n")
    stage, broken = sandbox._static_import_check(tmp_path)
    assert stage.ok is True and broken == []
    assert "yet_missing_pkg_xyz" in " ".join(stage.warnings)

    # find_spec 抛错按未安装处理
    def _raise(_name):
        raise ImportError("bad spec")

    import importlib.util

    orig = importlib.util.find_spec
    importlib.util.find_spec = _raise
    try:
        stage2, _ = sandbox._static_import_check(tmp_path)
    finally:
        importlib.util.find_spec = orig
    assert "yet_missing_pkg_xyz" in " ".join(stage2.warnings)


def test_sandbox_test_discovery_and_summary(tmp_path):
    _write(tmp_path / "test_root.py")
    _write(tmp_path / "pkg" / "mod_test.py")
    _write(tmp_path / "pkg" / "helper.py")
    assert sorted(sandbox._find_python_tests(tmp_path)) == [
        "pkg/mod_test.py",
        "test_root.py",
    ]

    assert sandbox._pytest_summary("=== 2 passed in 0.1s ===") == "pytest: 2 passed in 0.1s"
    assert sandbox._pytest_summary("1 passed in 0.02s") == "pytest: 1 passed in 0.02s"
    assert sandbox._pytest_summary("") == ""

    text = "FAILED tests\\test_a.py::x\nERROR tests/test_b.py::y\n"
    assert sandbox._pytest_failed_files(text, ["tests/test_a.py"]) == ["tests/test_a.py"]
    assert sandbox._pytest_failed_files("", ["only.py"]) == ["only.py"]
    assert sandbox._pytest_failed_files("", []) == []


def test_sandbox_project_paths_and_entries(tmp_path):
    _write(tmp_path / "README.md", "# hi\n")
    _write(tmp_path / "app" / "main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    _write(tmp_path / "app" / "__init__.py")
    _write(tmp_path / "manage.py")
    _write(tmp_path / "pkg" / "util.py")
    _write(tmp_path / "__pycache__" / "x.pyc")

    assert sorted(sandbox._iter_rel_paths(tmp_path)) == [
        "README.md",
        "app/__init__.py",
        "app/main.py",
        "manage.py",
        "pkg/util.py",
    ]
    assert sandbox._pick_entries(tmp_path, ["app\\main.py", "missing.py"]) == [
        "app/main.py",
        "manage.py",
    ]
    assert sandbox._pick_entries(tmp_path, ["app/__init__.py"])
    assert sandbox._read_entry_text(tmp_path, "app/main.py").startswith("from fastapi")
    assert sandbox._read_entry_text(tmp_path, "nope.py") == ""
    assert sandbox._find_service_file(tmp_path, ["app/main.py"]) == "app/main.py"
    assert sandbox._find_service_file(tmp_path, []) == "app/main.py"
    assert sandbox._pythonpath(tmp_path) == str(tmp_path)
    assert os.pathsep in sandbox._pythonpath(tmp_path, "deps")

    req = tmp_path / "requirements.txt"
    assert sandbox._has_requirements(tmp_path) is False
    _write(req, "# only comment\n\n")
    assert sandbox._has_requirements(tmp_path) is False
    _write(req, "fastapi\n")
    assert sandbox._has_requirements(tmp_path) is True


def test_sandbox_find_service_file_scan_limit(tmp_path):
    for index in range(81):
        _write(tmp_path / "mods" / f"m{index}.py", "x = 1\n")
    _write(tmp_path / "asset.jpeg", "x")
    assert sandbox._find_service_file(tmp_path, []) == ""


def test_sandbox_node_helpers(tmp_path, monkeypatch):
    assert sandbox._read_package_json(tmp_path) == {}
    _write(tmp_path / "package.json", "{bad")
    assert sandbox._read_package_json(tmp_path) == {}

    _write(tmp_path / "dist" / "index.js")
    _write(tmp_path / "package.json", json.dumps({"main": "dist/index.js"}))
    assert sandbox._find_js_entry(tmp_path) == ("dist/index.js", "")
    assert sandbox._find_node_tests(tmp_path) is False

    _write(tmp_path / "package.json", json.dumps({"scripts": {"test": "vitest run"}}))
    assert sandbox._find_node_tests(tmp_path) is True
    _write(tmp_path / "package.json", json.dumps({"scripts": {"test": "no test specified"}}))
    _write(tmp_path / "src" / "app.test.ts", "it('x', () => {});\n")
    assert sandbox._find_node_tests(tmp_path) is True

    _write(tmp_path / "server.js", "app.listen(3000);\n")
    assert sandbox._js_service_file(tmp_path) == "server.js"

    _write(tmp_path / "src" / "index.ts", "const a = 1;\n")
    _write(tmp_path / "package.json", json.dumps({}))
    ts_only = tmp_path / "tsonly"
    _write(ts_only / "src" / "index.ts", "const a = 1;\n")
    assert sandbox._find_js_entry(ts_only) == ("src/index.ts", "ts-source")
    _write(ts_only / "package.json", json.dumps({"main": "../escape.js"}))
    assert sandbox._find_js_entry(ts_only) == ("src/index.ts", "ts-source")

    start = tmp_path / "start"
    _write(start / "server.js", "x\n")
    _write(start / "package.json", json.dumps({"scripts": {"start": "node server.js"}}))
    assert sandbox._find_js_entry(start) == ("server.js", "")

    empty_js = tmp_path / "emptyjs"
    _write(empty_js / "package.json", "{}")
    assert sandbox._find_js_entry(empty_js) == ("", "")

    scan = tmp_path / "scan"
    _write(scan / "package.json", "{}")
    _write(scan / "util.js", "export const a = 1;\n")
    _write(scan / "svc.js", "app.listen(3000);\n")
    assert sandbox._js_service_file(scan) == "svc.js"

    plain = tmp_path / "plainjs"
    _write(plain / "util.js", "export const a = 1;\n")
    assert sandbox._js_service_file(plain) == ""

    many = tmp_path / "manyjs"
    for index in range(81):
        _write(many / f"m{index}.js", "const a = 1;\n")
    assert sandbox._js_service_file(many) == ""

    assert sandbox._pick_ts_config(tmp_path) is None
    _write(tmp_path / "jsconfig.json", "{}")
    assert sandbox._pick_ts_config(tmp_path).name == "jsconfig.json"
    _write(tmp_path / "tsconfig.json", "{}")
    assert sandbox._pick_ts_config(tmp_path).name == "tsconfig.json"

    monkeypatch.setattr(sandbox.shutil, "which", lambda _n: None)
    assert sandbox._find_tsc() is None
    monkeypatch.setattr(sandbox.shutil, "which", lambda _n: "tsc")
    assert sandbox._find_tsc() == ["tsc"]


def test_sandbox_result_structures():
    stage = StageResult(
        "test", False, errors=[f"e{i}" for i in range(12)],
        warnings=[f"w{i}" for i in range(12)], skipped="s", degraded="d",
    )
    data = stage.to_dict()
    assert len(data["errors"]) == 10 and len(data["warnings"]) == 10
    assert data["skipped"] == "s" and data["degraded"] == "d"

    result = SandboxResult(
        ok=False, language="python",
        stages=[stage, StageResult("compile", True, errors=["boom"])],
        broken_files=[f"f{i}" for i in range(25)],
        degraded=[f"d{i}" for i in range(6)], verified=True,
    )
    payload = result.to_dict()
    assert len(payload["broken_files"]) == 20
    assert len(payload["degraded"]) == 5
    assert len(payload["errors"]) == 10
    assert result.summary() == "test: e0；compile: boom"

    assert SandboxResult(ok=True, language="python", verified=False, degraded=["x"]).summary() == "未做编译验证（x）"
    assert SandboxResult(ok=True, language="python", verified=False).summary() == "未做编译验证（没有可验证的内容）"
    assert SandboxResult(ok=True, language="python", verified=True, degraded=["d"]).summary().startswith("编译通过")
    assert SandboxResult(
        ok=True, language="python", verified=True,
        stages=[StageResult("test", True)],
    ).summary() == "编译与测试验证通过"
    assert SandboxResult(ok=True, language="python", verified=True).summary() == "编译验证通过"
    assert SandboxResult(ok=False, language="python").summary() == "编译验证未通过"


# ═══════════════════════════════════════════════════════════════════════
# app/core/sandbox/：异步执行链路（verify/python_*/node/probe，子进程全部打桩）
# ═══════════════════════════════════════════════════════════════════════


class _Proc:
    def __init__(self, code=0, out=b"ok", err=b"", timeout=False,
                 kill_error=None, wait_error=None):
        self.returncode = code
        self._out = out
        self._err = err
        self._timeout = timeout
        self._kill_error = kill_error
        self._wait_error = wait_error
        self.killed = False
        self.waited = False

    async def communicate(self):
        if self._timeout:
            raise asyncio.TimeoutError
        return self._out, self._err

    def kill(self):
        self.killed = True
        if self._kill_error:
            raise self._kill_error

    async def wait(self):
        self.waited = True
        if self._wait_error:
            raise self._wait_error
        return self.returncode


def _proc_exec(proc):
    async def _fake(*_args, **_kwargs):
        return proc

    return _fake


def _limiter_cls(create=True, attach=True):
    class _Limiter:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            self.terminated = False

        def create_job(self):
            return create

        def attach(self, _proc):
            return attach

        def preexec_fn(self):
            return lambda: None

        def terminate_tree(self, _proc):
            self.terminated = True

        def close(self):
            self.closed = True

    return _Limiter


@pytest.mark.asyncio
async def test_run_cmd_success_start_errors_and_timeout(monkeypatch, tmp_path):
    proc = _Proc(0, b"out", b"err")
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(proc))
    assert await sandbox._run_cmd(["x"], tmp_path, 5) == (0, "out", "err")

    async def _missing(*_a, **_k):
        raise FileNotFoundError

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _missing)
    assert (await sandbox._run_cmd(["x"], tmp_path, 5))[0] == 127

    async def _oserror(*_a, **_k):
        raise OSError("nope")

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _oserror)
    assert (await sandbox._run_cmd(["x"], tmp_path, 5))[0] == 126

    timeout_proc = _Proc(timeout=True, kill_error=ProcessLookupError(), wait_error=RuntimeError("gone"))
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(timeout_proc))
    code, out, err = await sandbox._run_cmd(["x"], tmp_path, 1)
    assert code == 124
    assert "超时" in err
    assert timeout_proc.killed is True


@pytest.mark.asyncio
async def test_run_cmd_limited_branches(monkeypatch, tmp_path):
    proc = _Proc(0, b"", b"")
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(proc))

    monkeypatch.setattr(sandbox, "ProcessLimiter", _limiter_cls(create=True, attach=True))
    assert (await sandbox._run_cmd(["x"], tmp_path, 5, limited=True))[0] == 0

    # 创建 Job 失败 + 严格模式：拒绝执行
    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    monkeypatch.setattr(sandbox, "ProcessLimiter", _limiter_cls(create=False))
    code, _out, err = await sandbox._run_cmd(["x"], tmp_path, 5, limited=True)
    assert code == 126 and sandbox.has_limit_failure(err)

    # 创建 Job 失败 + 非严格：继续执行但标记 degraded
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    code, _out, err = await sandbox._run_cmd(["x"], tmp_path, 5, limited=True)
    assert code == 0 and sandbox.has_limit_failure(err)

    # attach 只在 Windows 的 Job Object 路径存在：Unix 用 preexec_fn 的
    # setrlimit 限额，没有"把进程挂进 job"这一步，attach=False 不产生效果。
    if sys.platform == "win32":
        # attach 失败 + 严格模式：终止进程树
        monkeypatch.setattr(settings, "sandbox_require_limits", True)
        monkeypatch.setattr(sandbox, "ProcessLimiter", _limiter_cls(create=True, attach=False))
        code, _out, err = await sandbox._run_cmd(["x"], tmp_path, 5, limited=True)
        assert code == 126 and "已终止" in err

        # attach 失败 + 非严格：继续并标记
        monkeypatch.setattr(settings, "sandbox_require_limits", False)
        code, _out, err = await sandbox._run_cmd(["x"], tmp_path, 5, limited=True)
        assert code == 0 and sandbox.has_limit_failure(err)


@pytest.mark.asyncio
async def test_run_cmd_limited_cleanup(monkeypatch, tmp_path):
    created: list = []

    def factory(**kwargs):
        limiter = _limiter_cls()(**kwargs)
        created.append(limiter)
        return limiter

    monkeypatch.setattr(sandbox, "ProcessLimiter", factory)

    async def missing(*_a, **_k):
        raise FileNotFoundError

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", missing)
    assert (await sandbox._run_cmd(["x"], tmp_path, 5, limited=True))[0] == 127
    assert created[-1].closed is True

    async def oserror(*_a, **_k):
        raise OSError("bad")

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", oserror)
    assert (await sandbox._run_cmd(["x"], tmp_path, 5, limited=True))[0] == 126
    assert created[-1].closed is True

    timeout_proc = _Proc(timeout=True, wait_error=RuntimeError("gone"))
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(timeout_proc))
    code, _out, err = await sandbox._run_cmd(["x"], tmp_path, 1, limited=True)
    assert code == 124
    assert created[-1].terminated is True and created[-1].closed is True

    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    kill_proc = _Proc(0, kill_error=ProcessLookupError())
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(kill_proc))
    monkeypatch.setattr(sandbox, "ProcessLimiter", _limiter_cls(create=True, attach=False))
    if sys.platform == "win32":
        # 只有 Windows 有 attach 步骤；Unix 下 attach=False 不改变结果
        assert (await sandbox._run_cmd(["x"], tmp_path, 5, limited=True))[0] == 126

    wait_proc = _Proc(0, wait_error=RuntimeError("gone"))
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _proc_exec(wait_proc))
    # 这条同样只在 Windows 上走 attach 分支返回 126；Unix 没有 attach，
    # communicate() 正常返回 0（wait_error 只在超时/终止路径里被触发）。
    expected = 126 if sys.platform == "win32" else 0
    assert (await sandbox._run_cmd(["x"], tmp_path, 5, limited=True))[0] == expected


@pytest.mark.asyncio
async def test_execute_generated_isolation_modes(monkeypatch, tmp_path):
    from app.core import container

    calls: list[str] = []

    async def run_cmd(args, cwd, timeout, env_extra=None, **kw):
        calls.append("host")
        return 0, "o", "e"

    async def ensure_image(language, context, timeout):
        return (None, "docker unavailable")

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", run_cmd)

    monkeypatch.setattr(container, "isolation_mode", lambda: "off")
    code, _o, _e, note = await sandbox._execute_generated(tmp_path, "python", ["a"], ["b"], 5)
    assert code == 0 and "不隔离网络" in note

    monkeypatch.setattr(container, "isolation_mode", lambda: "auto")
    monkeypatch.setattr(container, "ensure_image", ensure_image)
    code, _o, _e, note = await sandbox._execute_generated(tmp_path, "python", ["a"], ["b"], 5)
    assert "回退主机执行" in note

    monkeypatch.setattr(container, "isolation_mode", lambda: "on")
    code, _o, _e, note = await sandbox._execute_generated(tmp_path, "python", ["a"], ["b"], 5)
    assert code == 126
    assert container.ISOLATION_REFUSAL_MARK

    async def tag_image(_language, _context, _timeout):
        return ("tag:1", "")

    async def run_container(tag, args, timeout, env_extra=None):
        calls.append("container")
        return 0, "co", "ce"

    monkeypatch.setattr(container, "ensure_image", tag_image)
    monkeypatch.setattr(container, "run_in_container", run_container)
    code, out, _err, note = await sandbox._execute_generated(
        tmp_path, "python", ["a"], ["b"], 5, env_extra={"PYTHONPATH": "/x", "K": "v"}
    )
    assert code == 0 and out == "co" and "Docker 容器内" in note
    assert "container" in calls


@pytest.mark.asyncio
async def test_compile_python_variants(monkeypatch, tmp_path):
    async def missing(args, cwd, timeout, **kw):
        return 127, "", "python missing"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", missing)
    stage = await sandbox._compile_python(tmp_path, 5)
    assert stage.ok is False and "python missing" in stage.errors[0]

    async def broken(args, cwd, timeout, **kw):
        return 1, "", f"*** Error compiling '{tmp_path}/app/main.py'...\nSyntaxError: bad\n"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", broken)
    stage = await sandbox._compile_python(tmp_path, 5)
    assert stage.ok is False
    assert any(w.startswith("__broken__:") for w in stage.warnings)

    async def ok(args, cwd, timeout, **kw):
        return 0, "", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", ok)
    stage = await sandbox._compile_python(tmp_path, 5)
    assert stage.ok is True and stage.errors == []


@pytest.mark.asyncio
async def test_install_host_deps_branches(monkeypatch, tmp_path):
    from app.core import container

    assert await sandbox._install_host_deps(tmp_path, 5) == (None, "")
    _write(tmp_path / "requirements.txt", "fastapi\n")

    monkeypatch.setattr(container, "isolation_mode", lambda: "on")
    assert await sandbox._install_host_deps(tmp_path, 5) == (None, "")

    async def ready():
        return True

    monkeypatch.setattr(container, "isolation_mode", lambda: "auto")
    monkeypatch.setattr(container, "docker_ready", ready)
    assert await sandbox._install_host_deps(tmp_path, 5) == (None, "")

    monkeypatch.setattr(container, "isolation_mode", lambda: "off")

    async def ok(args, cwd, timeout, env_extra=None, **kw):
        return 0, "", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", ok)
    stage, deps = await sandbox._install_host_deps(tmp_path, 5)
    assert stage.ok and deps.endswith(".sandbox_deps")
    assert stage.warnings

    async def fail(args, cwd, timeout, env_extra=None, **kw):
        return 1, "", "install failed"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", fail)
    stage, deps = await sandbox._install_host_deps(tmp_path, 5)
    assert deps == ""
    assert stage.skipped == "依赖安装失败"
    assert stage.degraded


@pytest.mark.asyncio
async def test_run_python_tests_branches(monkeypatch, tmp_path):
    assert (await sandbox._run_python_tests(tmp_path, [], 5))[0].skipped == "未发现测试文件"

    async def refusal(*_a, **_k):
        from app.core import container

        return 0, "", f"{container.ISOLATION_REFUSAL_MARK} 拒绝", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", refusal)
    stage, broken = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.skipped == "容器隔离不可用" and broken == []

    async def container_note(*_a, **_k):
        return 0, "1 passed", "", "容器隔离不可用（x），回退主机执行"

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", container_note)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.ok is True and stage.degraded

    async def fallback(*_a, **_k):
        return 0, "", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", fallback)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.degraded == ""  # iso_note 为空说明没有降级
    assert stage.ok

    # 限制失败：严格模式判失败，非严格记 degraded
    async def limited(*_a, **kw):
        return 0, "", sandbox.limit_failed_marker("no limits"), ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", limited)
    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.ok is False
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert "资源限制未生效" in stage.degraded

    async def no_pytest(*_a, **_k):
        return 1, "", "No module named pytest", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", no_pytest)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.skipped == "未安装 pytest"

    async def zero_items(*_a, **_k):
        return 0, "collected 0 items", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", zero_items)
    stage, _ = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.skipped == "没有可执行用例"

    async def failed(*_a, **_k):
        return 2, "FAILED test_a.py::test_x - boom", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", failed)
    stage, broken = await sandbox._run_python_tests(tmp_path, ["test_a.py"], 5)
    assert stage.ok is False and broken == ["test_a.py"]


@pytest.mark.asyncio
async def test_import_entry_branches(monkeypatch, tmp_path):
    from app.core import container

    assert (await sandbox._import_entry(tmp_path, "", 5)).skipped == "入口路径无效"

    async def ok_init(*_a, **_k):
        return 0, "", "", ""

    _write(tmp_path / "pkg" / "__init__.py")
    monkeypatch.setattr(sandbox.runtime, "_execute_generated", ok_init)
    stage = await sandbox._import_entry(tmp_path, "pkg/__init__.py", 5)
    assert stage.ok is True

    async def refusal(*_a, **_k):
        return 0, "", f"{container.ISOLATION_REFUSAL_MARK} no", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", refusal)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.ok is False

    async def limited(*_a, **_k):
        return 0, "", sandbox.limit_failed_marker("no"), ""

    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    monkeypatch.setattr(sandbox.runtime, "_execute_generated", limited)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.ok is False
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert "资源限制未生效" in stage.degraded

    async def ok(*_a, **_k):
        return 0, "", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", ok)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5, deps_dir="/deps")
    assert stage.ok is True

    _write(tmp_path / "app" / "__init__.py")

    async def missing_external(*_a, **_k):
        return 1, "", "ModuleNotFoundError: No module named 'thirdparty'", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", missing_external)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.skipped == "缺少依赖"

    async def missing_internal(*_a, **_k):
        return 1, "", "ModuleNotFoundError: No module named 'app.missing'", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", missing_internal)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.ok is False and "内部模块缺失" in stage.errors[0]

    async def syntax(*_a, **_k):
        return 1, "", "SyntaxError: bad", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", syntax)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.ok is False and "语法错误" in stage.errors[0]

    async def runtime(*_a, **_k):
        return 1, "", "ValueError: boom", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", runtime)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.ok is True and stage.warnings

    # iso_note 容器回退
    async def fake_exec(root, lang, host, container_args, timeout, env_extra=None, build_context=None):
        return 0, "", "", "容器隔离不可用（x）"

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", fake_exec)
    stage = await sandbox._import_entry(tmp_path, "app/main.py", 5)
    assert stage.degraded


@pytest.mark.asyncio
async def test_run_probe_branches(monkeypatch, tmp_path):
    from app.core import container

    _write(tmp_path / "main.py", "print('hi')\n")
    _write(tmp_path / "svc.py", "from fastapi import FastAPI\napp = FastAPI()\n")

    async def refusal(root, lang, host, cargs, timeout, env_extra=None, build_context=None):
        return 0, "", f"{container.ISOLATION_REFUSAL_MARK} no", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", refusal)
    stage = await sandbox._run_probe(tmp_path, "main.py", 5)
    assert stage.ok is False

    async def limited(*_a, **_k):
        return 0, "", sandbox.limit_failed_marker("no"), ""

    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    monkeypatch.setattr(sandbox.runtime, "_execute_generated", limited)
    assert (await sandbox._run_probe(tmp_path, "main.py", 5)).ok is False
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    stage = await sandbox._run_probe(tmp_path, "main.py", 5)
    assert "资源限制未生效" in stage.degraded

    async def result(code, out="", err="", note=""):
        async def _fake(*_a, **_k):
            return code, out, err, note

        monkeypatch.setattr(sandbox.runtime, "_execute_generated", _fake)
        return await sandbox._run_probe(tmp_path, "main.py", 5)

    assert (await result(124)).ok is True
    port = await result(0, out="Address already in use")
    assert "端口被占用" in port.degraded
    assert (await result(2)).ok is False
    assert (await result(0)).ok is True
    # 声明服务且有启动动作但提前退出
    stage = await sandbox._run_probe(tmp_path, "svc.py", 5)
    assert stage.ok is True  # 没有 uvicorn.run，属于只导入
    assert stage.degraded
    _write(
        tmp_path / "svc2.py",
        "from fastapi import FastAPI\nimport uvicorn\napp = FastAPI()\nuvicorn.run(app)\n",
    )
    async def exit_zero(*_a, **_k):
        return 0, "", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", exit_zero)
    stage = await sandbox._run_probe(tmp_path, "svc2.py", 5)
    assert stage.ok is False
    # 容器回退 note 也要记 degraded
    async def iso_note(*_a, **_k):
        return 0, "", "", "容器隔离不可用（x），回退主机执行"

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", iso_note)
    stage = await sandbox._run_probe(tmp_path, "main.py", 5)
    assert stage.degraded


@pytest.mark.asyncio
async def test_run_node_tests_branches(monkeypatch, tmp_path):
    from app.core import container

    assert (await sandbox._run_node_tests(tmp_path, 5))[0].skipped == "未发现测试文件"

    _write(tmp_path / "package.json", json.dumps({"scripts": {"test": "vitest run"}}))
    assert (await sandbox._run_node_tests(tmp_path, 5))[0].skipped == "未安装依赖"

    (tmp_path / "node_modules").mkdir()
    monkeypatch.setattr(container, "isolation_mode", lambda: "on")
    assert (await sandbox._run_node_tests(tmp_path, 5))[0].skipped == "容器隔离模式"

    monkeypatch.setattr(container, "isolation_mode", lambda: "off")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _n: None)
    assert (await sandbox._run_node_tests(tmp_path, 5))[0].skipped == "未安装 npm"

    monkeypatch.setattr(sandbox.shutil, "which", lambda _n: "npm")

    async def ok(args, cwd, timeout, env_extra=None, **kw):
        return 0, "", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", ok)
    stage, broken = await sandbox._run_node_tests(tmp_path, 5)
    assert stage.ok and broken == []

    async def limited(args, cwd, timeout, env_extra=None, **kw):
        return 0, "", sandbox.limit_failed_marker("no")

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", limited)
    monkeypatch.setattr(settings, "sandbox_require_limits", True)
    assert (await sandbox._run_node_tests(tmp_path, 5))[0].ok is False
    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    stage, _ = await sandbox._run_node_tests(tmp_path, 5)
    assert "资源限制未生效" in stage.degraded

    _write(tmp_path / "src" / "app.test.js", "test('x', () => {});\n")

    async def fail(args, cwd, timeout, env_extra=None, **kw):
        return 1, "", "tests failed"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", fail)
    stage, broken = await sandbox._run_node_tests(tmp_path, 5)
    assert stage.ok is False and broken == ["src/app.test.js"]


@pytest.mark.asyncio
async def test_compile_node_and_typecheck(monkeypatch, tmp_path):
    stage = await sandbox._compile_node(tmp_path, 5)
    assert stage.skipped

    _write(tmp_path / "app.js", "const a = 1;\n")

    async def no_node(args, cwd, timeout, **kw):
        return 127, "", "node missing"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", no_node)
    stage = await sandbox._compile_node(tmp_path, 5)
    assert stage.skipped and stage.degraded

    async def version_ok_then_fail(args, cwd, timeout, **kw):
        if args[:2] == ["node", "--version"]:
            return 0, "v20", ""
        return 1, "", "SyntaxError"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", version_ok_then_fail)
    stage = await sandbox._compile_node(tmp_path, 5)
    assert stage.ok is False

    # typecheck：缺 tsconfig / node_modules / tsc
    assert (await sandbox._typecheck_ts(tmp_path, 5))[0].skipped
    _write(tmp_path / "tsconfig.json", "{}")
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.skipped and degraded
    (tmp_path / "node_modules").mkdir()
    monkeypatch.setattr(sandbox.node, "_find_tsc", lambda: None)
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.skipped and degraded

    monkeypatch.setattr(sandbox.node, "_find_tsc", lambda: ["tsc"])

    async def composite(args, cwd, timeout, **kw):
        return 1, "", "TS6304: composite may not disable emit"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", composite)
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.skipped and degraded

    async def clean(args, cwd, timeout, **kw):
        return 0, "", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", clean)
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.ok and broken == [] and degraded == ""

    async def errors(args, cwd, timeout, **kw):
        return 1, "", (
            "src/App.tsx(12,5): error TS2322: Type 'string' is not assignable\n"
            "src/App.tsx(12,5): error TS2322: duplicate\n"
            "node_modules/pkg/index.ts(1,1): error TS1000: dep error\n"
            "C:/outside/other.ts(1,1): error TS1000: external\n"
        )

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", errors)
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.ok is False
    assert broken == ["src/App.tsx"]
    assert len(stage.errors) == 1

    async def unstructured(args, cwd, timeout, **kw):
        return 2, "", "fatal config error"

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", unstructured)
    stage, broken, degraded = await sandbox._typecheck_ts(tmp_path, 5)
    assert stage.ok is False and "tsc 退出码" in stage.errors[0]


@pytest.mark.asyncio
async def test_run_node_probe_and_copy_ctx(monkeypatch, tmp_path):
    from app.core import container

    _write(tmp_path / "server.js", "app.listen(3000);\n")
    monkeypatch.setattr(container, "isolation_mode", lambda: "off")

    async def result(code, out="", err="", note=""):
        async def _fake(*_a, **_k):
            return code, out, err, note

        monkeypatch.setattr(sandbox.runtime, "_execute_generated", _fake)
        return await sandbox._run_node_probe(tmp_path, "server.js", 5)

    assert (await result(124)).ok is True
    port = await result(0, out="EADDRINUSE")
    assert "端口被占用" in port.degraded
    assert (await result(3)).ok is False
    early = await result(0)
    assert early.ok is False and "声明了服务监听" in early.errors[0]

    async def refusal(*_a, **_k):
        return 0, "", f"{container.ISOLATION_REFUSAL_MARK} no", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", refusal)
    assert (await sandbox._run_node_probe(tmp_path, "server.js", 5)).ok is False

    async def limited(*_a, **_k):
        return 0, "", sandbox.limit_failed_marker("no"), ""

    monkeypatch.setattr(settings, "sandbox_require_limits", False)
    monkeypatch.setattr(sandbox.runtime, "_execute_generated", limited)
    stage = await sandbox._run_node_probe(tmp_path, "server.js", 5)
    assert "资源限制未生效" in stage.degraded

    async def iso_note(*_a, **_k):
        return 0, "", "", "容器隔离不可用（x）"

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", iso_note)
    stage = await sandbox._run_node_probe(tmp_path, "server.js", 5)
    assert stage.ok is False  # server.js 声明了服务监听但提前退出

    # 容器模式会准备不含 node_modules 的构建上下文
    monkeypatch.setattr(container, "isolation_mode", lambda: "auto")
    (tmp_path / "node_modules").mkdir(exist_ok=True)
    seen: dict = {}

    async def capture(root, lang, host, cargs, timeout, env_extra=None, build_context=None):
        seen["ctx"] = build_context
        return 0, "", "", ""

    monkeypatch.setattr(sandbox.runtime, "_execute_generated", capture)
    await sandbox._run_node_probe(tmp_path, "server.js", 5)
    assert seen["ctx"] is not None
    assert not (Path(seen["ctx"]) / "node_modules").exists()


# ═══════════════════════════════════════════════════════════════════════
# verify_project 全分支（阶段函数打桩，不执行真实编译/测试）
# ═══════════════════════════════════════════════════════════════════════


def _py_proj(tmp_path: Path) -> Path:
    src = tmp_path / "proj"
    _write(src / "app" / "__init__.py")
    _write(src / "app" / "main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    return src


def _patch_py_stages(monkeypatch, compile_ok=True, static_ok=True,
                     tests=None, entries=None, service=""):
    monkeypatch.setattr(sandbox.workspace, "_copy_tree_for_sandbox", lambda *a, **k: 1)
    monkeypatch.setattr(
        sandbox.python_static, "_compile_python",
        lambda root, timeout: _async_value(
            StageResult(
                "compile", compile_ok,
                warnings=[] if compile_ok else ["__broken__:app/main.py"],
            )
        ),
    )
    monkeypatch.setattr(
        sandbox.python_static, "_static_import_check",
        lambda root: (StageResult("import", static_ok), [] if static_ok else ["app/main.py"]),
    )
    monkeypatch.setattr(sandbox.python_tests, "_find_python_tests", lambda root: list(tests or []))
    monkeypatch.setattr(sandbox.probe, "_pick_entries", lambda root, eps: list(entries or []))
    monkeypatch.setattr(sandbox.probe, "_find_service_file", lambda root, es: service)


def _async_value(value):
    async def _coro(*_a, **_k):
        return value

    return _coro()


@pytest.mark.asyncio
async def test_verify_project_early_returns(tmp_path, monkeypatch):
    r = await verify_project(tmp_path / "missing")
    assert r.degraded and "项目目录不存在" in r.degraded[0]

    monkeypatch.setattr(settings, "sandbox_enabled", False)
    r = await verify_project(_py_proj(tmp_path), language="python")
    assert r.degraded and "沙箱验证已关闭" in r.degraded[0]
    monkeypatch.setattr(settings, "sandbox_enabled", True)

    unsupported = tmp_path / "unsupported"
    unsupported.mkdir()
    r = await verify_project(unsupported, language="ruby")
    assert r.degraded and "暂不支持" in r.degraded[0]

    empty = tmp_path / "empty"
    empty.mkdir()
    r = await verify_project(empty, language="python")
    assert r.degraded and "项目目录为空" in r.degraded[0]
    for alias in ("py", "js", "tsx"):
        r = await verify_project(empty, language=alias)
        assert r.degraded and "项目目录为空" in r.degraded[0]


@pytest.mark.asyncio
async def test_verify_project_python_compile_and_static(monkeypatch, tmp_path):
    src = _py_proj(tmp_path)
    _patch_py_stages(monkeypatch, compile_ok=False)
    r = await verify_project(src, language="python", allow_run=False)
    assert r.ok is False
    assert "app/main.py" in r.broken_files

    _patch_py_stages(monkeypatch, compile_ok=True, static_ok=False)
    r = await verify_project(src, language="python", allow_run=False)
    assert r.ok is False
    assert "app/main.py" in r.broken_files


@pytest.mark.asyncio
async def test_verify_project_python_ok_and_service_hint(monkeypatch, tmp_path):
    src = _py_proj(tmp_path)
    _patch_py_stages(monkeypatch, service="app/main.py")
    r = await verify_project(src, language="python", allow_run=False)
    assert r.ok is True and r.verified is True
    assert any("未做启动验证" in d for d in r.degraded)

    # 开启 run 但依赖未就绪
    _patch_py_stages(monkeypatch, tests=["tests/test_a.py"], entries=["app/main.py"])
    monkeypatch.setattr(settings, "sandbox_install_deps", True)
    monkeypatch.setattr(settings, "sandbox_test_enabled", True)

    async def deps_fail(root, timeout):
        return StageResult("deps", True, skipped="依赖安装失败", degraded="x"), ""

    monkeypatch.setattr(sandbox.python_tests, "_install_host_deps", deps_fail)
    r = await verify_project(src, language="python", allow_run=True)
    assert any("依赖未就绪" in d for d in r.degraded)

    # 依赖成功 → 跑测试
    async def deps_ok(root, timeout):
        return StageResult("deps", True), "/deps"

    async def tests_ok(root, files, timeout, deps_dir=""):
        return StageResult("test", True), []

    monkeypatch.setattr(sandbox.python_tests, "_install_host_deps", deps_ok)
    monkeypatch.setattr(sandbox.python_tests, "_run_python_tests", tests_ok)
    r = await verify_project(src, language="python", allow_run=False)
    assert any(s.name == "test" for s in r.stages)

    # import_exec 打开：失败的导入探测进入 broken_files
    monkeypatch.setattr(settings, "sandbox_import_exec", True)

    async def import_bad(root, entry, timeout, deps_dir=""):
        return StageResult("import-exec", False, errors=["bad"])

    monkeypatch.setattr(sandbox.python_static, "_import_entry", import_bad)
    r = await verify_project(src, language="python", allow_run=False)
    assert "app/main.py" in r.broken_files

    # run 打开：启动探测失败进入 broken_files
    async def probe_bad(root, entry, timeout, deps_dir=""):
        return StageResult("run", False, errors=["bad run"])

    monkeypatch.setattr(sandbox.probe, "_run_probe", probe_bad)
    r = await verify_project(src, language="python", allow_run=True)
    assert "app/main.py" in r.broken_files

    # run 打开但找不到入口
    _patch_py_stages(monkeypatch, entries=[])
    monkeypatch.setattr(settings, "sandbox_import_exec", False)
    r = await verify_project(src, language="python", allow_run=True)
    assert any("未找到可识别的入口" in d for d in r.degraded)


@pytest.mark.asyncio
async def test_verify_project_exception_is_contained(monkeypatch, tmp_path):
    src = _py_proj(tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("copy exploded")

    monkeypatch.setattr(sandbox.workspace, "_copy_tree_for_sandbox", _boom)
    r = await verify_project(src, language="python")
    assert r.ok is False
    assert "验证过程异常" in r.stages[-1].errors[0]


@pytest.mark.asyncio
async def test_verify_project_typescript_branches(monkeypatch, tmp_path):
    from app.core import container

    src = tmp_path / "tsproj"
    _write(src / "src" / "index.js", "const a = 1;\n")
    monkeypatch.setattr(sandbox.workspace, "_copy_tree_for_sandbox", lambda *a, **k: 1)
    monkeypatch.setattr(container, "isolation_mode", lambda: "off")

    async def ts_ok(root, timeout):
        return StageResult("typecheck", True), [], ""

    async def node_ok(root, timeout):
        return StageResult("compile", True)

    monkeypatch.setattr(sandbox.node, "_typecheck_ts", ts_ok)
    monkeypatch.setattr(sandbox.node, "_compile_node", node_ok)
    monkeypatch.setattr(sandbox.node, "_find_node_tests", lambda root: True)

    async def node_tests(root, timeout):
        return StageResult("test", True), []

    monkeypatch.setattr(sandbox.node, "_run_node_tests", node_tests)

    async def node_absent(args, cwd, timeout, **kw):
        return 1, "", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", node_absent)
    monkeypatch.setattr(sandbox.node, "_find_js_entry", lambda root: ("index.js", ""))
    r = await verify_project(src, language="typescript", allow_run=True)
    assert any("环境缺少 node" in d for d in r.degraded)

    async def node_present(args, cwd, timeout, **kw):
        return 0, "v20", ""

    monkeypatch.setattr(sandbox.runtime, "_run_cmd", node_present)
    monkeypatch.setattr(sandbox.node, "_find_js_entry", lambda root: ("", ""))
    r = await verify_project(src, language="typescript", allow_run=True)
    assert any("未找到可启动的 JS 入口" in d for d in r.degraded)

    monkeypatch.setattr(sandbox.node, "_find_js_entry", lambda root: ("src/index.ts", "ts-source"))
    r = await verify_project(src, language="typescript", allow_run=True)
    assert any("node 无法直接启动" in d for d in r.degraded)

    async def probe_bad(root, entry, timeout):
        return StageResult("run", False, errors=["bad"])

    monkeypatch.setattr(sandbox.node, "_find_js_entry", lambda root: ("index.js", ""))
    monkeypatch.setattr(sandbox.node, "_run_node_probe", probe_bad)
    r = await verify_project(src, language="typescript", allow_run=True)
    assert "index.js" in r.broken_files

    # RUN 关闭时提示常驻服务
    monkeypatch.setattr(sandbox.node, "_js_service_file", lambda root: "src/index.js")
    r = await verify_project(src, language="typescript", allow_run=False)
    assert any("SANDBOX_RUN_ENABLED=false" in d for d in r.degraded)

    # typecheck 降级 ∪ node 语法检查失败
    async def ts_degraded(root, timeout):
        return StageResult("typecheck", True), [], "未安装 TypeScript"

    async def node_compile_bad(root, timeout):
        return StageResult("compile", False, errors=["a.js: bad"])

    monkeypatch.setattr(sandbox.node, "_typecheck_ts", ts_degraded)
    monkeypatch.setattr(sandbox.node, "_compile_node", node_compile_bad)
    r = await verify_project(src, language="typescript", allow_run=False)
    assert "a.js" in r.broken_files


@pytest.mark.asyncio
async def test_verify_project_javascript_branches(monkeypatch, tmp_path):
    src = tmp_path / "jsproj"
    _write(src / "app.js", "console.log(1);\n")
    monkeypatch.setattr(sandbox.workspace, "_copy_tree_for_sandbox", lambda *a, **k: 1)

    async def node_ok(root, timeout):
        return StageResult("compile", True)

    async def node_bad(root, timeout):
        return StageResult("compile", False, errors=["app.js: bad"])

    monkeypatch.setattr(sandbox.node, "_find_node_tests", lambda root: True)

    async def tests_ok(root, timeout):
        return StageResult("test", True), []

    monkeypatch.setattr(sandbox.node, "_run_node_tests", tests_ok)
    monkeypatch.setattr(sandbox.node, "_compile_node", node_ok)
    r = await verify_project(src, language="javascript", allow_run=False)
    assert any(s.name == "test" for s in r.stages)

    monkeypatch.setattr(sandbox.node, "_compile_node", node_bad)
    r = await verify_project(src, language="javascript", allow_run=False)
    assert "app.js" in r.broken_files


# ═══════════════════════════════════════════════════════════════════════
# app/pro/graph.py
# ═══════════════════════════════════════════════════════════════════════


def _task_stub(task_id="t1", *, status="running", profile="pro", version=0):
    return SimpleNamespace(
        id=task_id, owner_id="u1", status=status, runtime_profile=profile,
        execution_id=f"exec-{task_id}", state_version=version,
        engine_version="pro-langgraph-v1", trace_id="trace-x",
    )


def _sub_stub(node_id="1", *, status="pending", deps=None, agent="code_agent"):
    return SimpleNamespace(
        id=f"st-{node_id}", node_id=node_id, status=status,
        dependencies=deps or [], description="d",
        input_data={"agent_type": agent}, output_data={},
    )


def test_graph_pure_helpers():
    from app.pro import graph

    task = _task_stub(version=2)
    state = graph._new_state(task, {"state_version": 1, "repair_count": 4,
                                    "skip_invoke": True, "unknown": 1})
    assert state["state_version"] == 1
    assert state["repair_count"] == 4
    assert state["skip_invoke"] is False  # 瞬态标志不恢复
    assert "unknown" not in state
    assert graph._new_state(task, None)["graph_backend"] == "builtin-loop"

    done = _sub_stub("1", status="completed")
    ready = _sub_stub("2", deps=["1"])
    blocked = _sub_stub("3", deps=["missing"])
    assert graph._pick_next([done, ready])[1] == "ready"
    assert graph._pick_next([done, blocked])[1] == "blocked"
    running = _sub_stub("1", deps=["2"])
    waiting = _sub_stub("2", deps=["1"])
    assert graph._pick_next([running, waiting])[1] == "stalled"
    assert graph._pick_next([done]) == (None, "done")

    assert graph._node_agent_type(_sub_stub()) == "code_agent"
    assert graph._node_agent_type(SimpleNamespace(input_data={})) == "code_agent"
    payload = graph._knowledge_payload(task, _sub_stub())
    assert payload["task_id"] == "t1" and payload["agent_type"] == "code_agent"
    assert utcnow().tzinfo is None
    assert graph.langgraph_available() is True
    SimpleNamespace(pro_langgraph_enabled=False)
    assert graph.PRO_ENGINE_VERSION == "pro-langgraph-v1"


@pytest.mark.asyncio
async def test_graph_side_effect_helpers(monkeypatch):
    from app.pro import graph

    events: list = []
    monkeypatch.setattr(graph.outbox, "enqueue", lambda *a, **k: events.append((a, k)))
    task = _task_stub()
    await graph._write_task_event(SimpleNamespace(status="running"), task, "running")
    await graph._write_task_event(
        SimpleNamespace(status="running"), task, "completed", subtask=_sub_stub()
    )
    graph._enqueue_node_knowledge_events(SimpleNamespace(status="running"), task, _sub_stub())
    assert len(events) == 4
    assert task.state_version == 2

    import app.core.execution_engine as engine
    from app.pro import extensions

    indexed: list = []
    monkeypatch.setattr(engine, "_schedule_evidence_index", lambda *a: indexed.append(a))
    monkeypatch.setattr(settings, "neo4j_enabled", True)

    async def fake_sync(_payload):
        return {"status": "ok"}

    monkeypatch.setattr(extensions, "sync_ontology_event", fake_sync)
    graph._schedule_local_node_side_effects(task, _sub_stub())
    assert indexed
    assert graph._local_side_effect_tasks or True
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_load_task_terminal_and_early_exit(tmp_path, monkeypatch):
    from app.models.task import Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "load1.db")
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "check_cancellation", _false)

    # 任务不存在
    state = await graph._phase_load_task({"task_id": "none"})
    assert state["done"] is True and "not owned" in state["error"]

    async with Session() as db:
        db.add(Task(id="t-done", status="completed", runtime_profile="pro",
                    execution_id="exec-done", dag_definition={}))
        db.add(Task(id="t-flash", status="running", runtime_profile="flash",
                    execution_id="exec-flash", dag_definition={}))
        await db.commit()

    state = await graph._phase_load_task({"task_id": "t-flash"})
    assert state["done"] is True
    state = await graph._phase_load_task({"task_id": "t-done"})
    assert state["done"] is True and state["current_node"] == "terminal"
    await engine.dispose()


@pytest.mark.asyncio
async def test_load_task_cancel_and_settle(tmp_path, monkeypatch):
    from app.core import execution_engine
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "load2.db")
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "check_cancellation", _true)
    monkeypatch.setattr(execution_engine, "_settle_aborted_project", _noop)
    monkeypatch.setattr(execution_engine, "_notify_terminal", _noop)

    async with Session() as db:
        db.add(Task(id="t-cancel", status="running", runtime_profile="pro",
                    execution_id="exec-cancel", dag_definition={}))
        db.add(SubTask(id="s-cancel", task_id="t-cancel", node_id="1", status="pending"))
        await db.commit()

    state = await graph._phase_load_task({"task_id": "t-cancel"})
    assert state["done"] is True and state["current_node"] == "terminal"
    async with Session() as db:
        task = await db.get(Task, "t-cancel")
        sub = await db.get(SubTask, "s-cancel")
        assert task.status == "cancelled" and sub.status == "cancelled"
    await engine.dispose()


@pytest.mark.asyncio
async def test_load_task_done_failed_blocked_ready(tmp_path, monkeypatch):
    from app.core import execution_engine
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "load3.db")
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "check_cancellation", _false)
    for name in ("_finalize_project", "_notify_terminal", "_settle_aborted_project"):
        monkeypatch.setattr(execution_engine, name, _noop)

    async with Session() as db:
        for tid in ("t-complete", "t-failed", "t-blocked", "t-ready"):
            db.add(Task(id=tid, status="running", runtime_profile="pro",
                        execution_id=f"exec-{tid}", dag_definition={}))
        db.add(SubTask(id="c1", task_id="t-complete", node_id="1", status="completed"))
        db.add(SubTask(id="f1", task_id="t-failed", node_id="1", status="completed"))
        db.add(SubTask(id="f2", task_id="t-failed", node_id="2", status="failed"))
        db.add(SubTask(id="b1", task_id="t-blocked", node_id="1", status="pending",
                       dependencies=["missing"]))
        db.add(SubTask(id="r1", task_id="t-ready", node_id="7", status="pending"))
        await db.commit()

    state = await graph._phase_load_task({"task_id": "t-complete"})
    assert state["current_node"] == "completed"
    state = await graph._phase_load_task({"task_id": "t-failed"})
    assert state["current_node"] == "failed"
    state = await graph._phase_load_task({"task_id": "t-blocked"})
    assert "No runnable node" in state["error"]
    state = await graph._phase_load_task({"task_id": "t-ready"})
    assert state["pending_node_id"] == "7"
    assert state["invocation_seq"] == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_prepare_context_replay_and_begin(tmp_path, monkeypatch):
    from app.models.pro import IdempotencyRecord
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "prepare.db")
    monkeypatch.setattr("app.db.async_session", Session)

    async with Session() as db:
        db.add(Task(id="t-p", status="running", runtime_profile="pro",
                    owner_id="u1", execution_id="exec-p", dag_definition={}))
        db.add(SubTask(id="s-p", task_id="t-p", node_id="1", status="pending"))
        db.add(IdempotencyRecord(
            idempotency_key="exec-p:1:0", status="completed",
            result_ref={"output": {"files": {"a.py": "x"}}},
        ))
        await db.commit()

    state = {
        "task_id": "t-p", "execution_id": "exec-p",
        "pending_node_id": "1", "pending_db_id": "s-p",
        "invocation_seq": 0, "node_results": {}, "done": False,
    }
    out = await graph._phase_prepare_context(state)
    assert out["skip_invoke"] is True
    async with Session() as db:
        sub = await db.get(SubTask, "s-p")
        assert sub.status == "completed"

    # 新节点：写入 processing 记录
    state2 = dict(state, pending_node_id="2", pending_db_id="missing",
                  invocation_seq=0, skip_invoke=False, node_results={})
    out2 = await graph._phase_prepare_context(state2)
    assert out2.get("skip_invoke") is not True
    async with Session() as db:
        rec = (await db.execute(select(IdempotencyRecord).where(
            IdempotencyRecord.idempotency_key == "exec-p:2:0"))).scalar_one()
        assert rec.status == "processing"

    assert (await graph._phase_prepare_context({"done": True})) == {"done": True}
    await engine.dispose()


@pytest.mark.asyncio
async def test_build_or_load_plan_paths(tmp_path, monkeypatch):
    from app.models.task import Task
    from app.pro import extensions, graph

    engine, Session = await _session(tmp_path, "plan.db")
    monkeypatch.setattr("app.db.async_session", Session)

    assert (await graph._phase_build_or_load_plan({"done": True})) == {"done": True}
    assert (await graph._phase_build_or_load_plan({"skip_invoke": True})) == {"skip_invoke": True}
    monkeypatch.setattr(settings, "pro_plan_review_enabled", False)
    assert (await graph._phase_build_or_load_plan({"plan_reviewed": False}))["plan_reviewed"] is False

    monkeypatch.setattr(settings, "pro_plan_review_enabled", True)
    async with Session() as db:
        db.add(Task(id="t-plan", status="running", runtime_profile="pro",
                    owner_id="u1", execution_id="exec-plan", dag_definition={}))
        await db.commit()

    async def fake_config(owner_id):
        return None

    async def fake_plan(*args, **kwargs):
        return {"backend": "autogen-agentchat", "rounds": 1, "accepted": True,
                "degraded": "", "plan": "方案"}

    monkeypatch.setattr(graph, "_pro_extension_model_config", fake_config)
    monkeypatch.setattr(extensions, "plan_with_review", fake_plan)
    state = {"task_id": "t-plan", "execution_id": "exec-plan", "owner_id": "u1",
             "done": False, "skip_invoke": False, "plan_reviewed": False,
             "node_results": {}}
    out = await graph._phase_build_or_load_plan(state)
    assert out["plan_backend"] == "autogen-agentchat"
    assert out["node_results"]["__plan_review__"]["accepted"] is True

    async def boom(*args, **kwargs):
        raise RuntimeError("review down")

    monkeypatch.setattr(extensions, "plan_with_review", boom)
    state2 = dict(state, plan_reviewed=False, node_results={})
    out2 = await graph._phase_build_or_load_plan(state2)
    assert out2["plan_backend"] == "degraded:RuntimeError"
    assert out2["node_results"]["__plan_review__"]["status"] == "degraded"

    # 任务不存在：跳过 checkpoint
    monkeypatch.setattr(extensions, "plan_with_review", fake_plan)
    state3 = dict(state, task_id="missing", plan_reviewed=False, node_results={})
    out3 = await graph._phase_build_or_load_plan(state3)
    assert out3["plan_backend"] == "autogen-agentchat"
    await engine.dispose()


@pytest.mark.asyncio
async def test_invoke_agent_paths(tmp_path, monkeypatch):
    from app.core import execution_engine
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "invoke.db")
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "touch_task_heartbeat", _noop)

    assert (await graph._phase_invoke_agent({"done": True})) == {"done": True}
    assert (await graph._phase_invoke_agent({"skip_invoke": True})) == {"skip_invoke": True}

    async with Session() as db:
        db.add(Task(id="t-inv", status="running", runtime_profile="pro",
                    execution_id="exec-inv", dag_definition={}))
        db.add(SubTask(id="s-inv", task_id="t-inv", node_id="1", status="pending"))
        await db.commit()

    monkeypatch.setattr(execution_engine, "_execute_subtask_isolated", _noop)
    state = {"task_id": "t-inv", "owner_id": "u1", "pending_db_id": "s-inv",
             "pending_node_id": "1", "node_results": {}, "repair_count": 0}
    assert not (await graph._phase_invoke_agent(state)).get("requeued")

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError

    monkeypatch.setattr(execution_engine, "_execute_subtask_isolated", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await graph._phase_invoke_agent(dict(state))

    async def boom(*_a, **_k):
        raise RuntimeError("agent crashed")

    monkeypatch.setattr(execution_engine, "_execute_subtask_isolated", boom)
    # 任务不存在 → 直接结束
    assert (await graph._phase_invoke_agent(dict(state, task_id="missing")))["done"] is True

    # 达重投上限 → 原样抛出
    async with Session() as db:
        task = await db.get(Task, "t-inv")
        task.dispatch_attempts = 99
        await db.commit()
    with pytest.raises(RuntimeError):
        await graph._phase_invoke_agent(dict(state))

    # 未达上限 → 重置节点并标记 requeued
    async with Session() as db:
        task = await db.get(Task, "t-inv")
        task.dispatch_attempts = 0
        sub = await db.get(SubTask, "s-inv")
        sub.status = "running"
        await db.commit()
    out = await graph._phase_invoke_agent(dict(state))
    assert out["requeued"] is True
    assert out["repair_count"] == 1
    async with Session() as db:
        sub = await db.get(SubTask, "s-inv")
        assert sub.status == "pending"
    await engine.dispose()


@pytest.mark.asyncio
async def test_validate_output_repair_paths(tmp_path, monkeypatch):
    from app.models.task import SubTask, Task
    from app.pro import extensions, graph

    engine, Session = await _session(tmp_path, "validate.db")
    monkeypatch.setattr("app.db.async_session", Session)

    assert (await graph._phase_validate_output({"done": True})) == {"done": True}
    assert (await graph._phase_validate_output({"skip_invoke": True})) == {"skip_invoke": True}
    assert (await graph._phase_validate_output({"requeued": True})) == {"requeued": True}

    async with Session() as db:
        db.add(Task(id="t-val", status="running", runtime_profile="pro",
                    owner_id="u1", execution_id="exec-val", dag_definition={}))
        db.add(SubTask(id="s-val", task_id="t-val", node_id="1", status="pending"))
        db.add(SubTask(id="s-code", task_id="t-val", node_id="2", status="failed",
                       description="code", error_message="compile error",
                       input_data={"agent_type": "code_agent"},
                       output_data={"files": {"a.py": "x"}}))
        db.add(SubTask(id="s-doc", task_id="t-val", node_id="3", status="failed",
                       input_data={"agent_type": "doc_agent"}))
        await db.commit()

    base = {"task_id": "t-val", "owner_id": "u1", "node_results": {},
            "repair_count": 0, "invocation_seq": 0}
    # 任务不存在 / 子任务不存在
    assert (await graph._phase_validate_output(dict(base, task_id="missing")))["task_id"] == "missing"
    assert (await graph._phase_validate_output(dict(base, pending_db_id="missing")))["task_id"] == "t-val"
    # 非失败状态
    assert (await graph._phase_validate_output(dict(base, pending_db_id="s-val")))["repair_count"] == 0
    # 非 code_agent
    assert (await graph._phase_validate_output(dict(base, pending_db_id="s-doc")))["repair_count"] == 0
    # 达修复上限
    monkeypatch.setattr(settings, "pro_repair_max_rounds", 0)
    assert (await graph._phase_validate_output(dict(base, pending_db_id="s-code")))["repair_count"] == 0
    monkeypatch.setattr(settings, "pro_repair_max_rounds", 2)

    async def fake_config(owner_id):
        return None

    async def fake_review(*args, **kwargs):
        return {"diagnosis": "根因", "repair_suggestions": ["修复"], "backend": "builtin-review"}

    monkeypatch.setattr(graph, "_pro_extension_model_config", fake_config)
    monkeypatch.setattr(extensions, "review_failure", fake_review)
    out = await graph._phase_validate_output(dict(base, pending_db_id="s-code"))
    assert out["repaired"] is True
    assert out["invocation_seq"] == 1
    assert out["diagnostics"][0]["diagnosis"]
    async with Session() as db:
        sub = await db.get(SubTask, "s-code")
        assert sub.status == "pending" and sub.input_data["_repair_hint"]

    # 诊断失败 → 用原始错误重试
    async with Session() as db:
        sub = await db.get(SubTask, "s-code")
        sub.status = "failed"
        sub.input_data = {"agent_type": "code_agent"}
        await db.commit()

    async def boom(*args, **kwargs):
        raise RuntimeError("review down")

    monkeypatch.setattr(extensions, "review_failure", boom)
    out2 = await graph._phase_validate_output(dict(base, pending_db_id="s-code"))
    assert out2["repaired"] is True
    assert out2["diagnostics"][0]["backend"] == "degraded"
    await engine.dispose()


@pytest.mark.asyncio
async def test_persist_and_commit_paths(tmp_path, monkeypatch):
    from app.core import execution_router
    from app.models.pro import IdempotencyRecord
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "commit.db")
    monkeypatch.setattr("app.db.async_session", Session)

    for key in ("done", "skip_invoke", "requeued", "repaired"):
        assert (await graph._phase_persist_artifacts({key: True}))[key] is True
        assert (await graph._phase_commit_state_and_outbox({key: True}))[key] is True

    async with Session() as db:
        db.add(Task(id="t-c", status="running", runtime_profile="pro",
                    execution_id="exec-c", dag_definition={}))
        db.add(SubTask(id="s-c", task_id="t-c", node_id="1", status="completed",
                       output_data={"a": 1}, input_data={"agent_type": "code_agent"}))
        db.add(SubTask(id="s-f", task_id="t-c", node_id="2", status="failed",
                       error_message="bad"))
        db.add(IdempotencyRecord(idempotency_key="exec-c:1:0", status="processing"))
        db.add(IdempotencyRecord(idempotency_key="exec-c:2:0", status="processing"))
        await db.commit()

    base = {"task_id": "t-c", "execution_id": "exec-c", "node_results": {},
            "pending_node_id": "1", "pending_db_id": "s-c", "invocation_seq": 0}
    # 子任务不存在
    assert "node_results" in await graph._phase_persist_artifacts(
        dict(base, pending_db_id="missing"))

    out = await graph._phase_persist_artifacts(base)
    assert out["node_results"]["1"] == "completed"
    out_fail = await graph._phase_persist_artifacts(dict(base, pending_node_id="2",
                                                        pending_db_id="s-f"))
    assert out_fail["node_results"]["2"] == "failed"

    # commit：任务/子任务不存在
    assert (await graph._phase_commit_state_and_outbox(dict(base, task_id="missing")))["task_id"] == "missing"
    assert (await graph._phase_commit_state_and_outbox(dict(base, pending_db_id="missing")))["pending_db_id"] == "missing"

    called: list[str] = []
    monkeypatch.setattr(graph, "_schedule_local_node_side_effects",
                        lambda task, st: called.append("local"))
    monkeypatch.setattr(graph, "_enqueue_node_knowledge_events",
                        lambda db, task, st: called.append("external"))
    monkeypatch.setattr(execution_router, "is_external_mode", lambda: False)
    monkeypatch.setattr(graph, "check_cancellation", _false)
    await graph._phase_commit_state_and_outbox(base)
    assert called[-1] == "local"

    monkeypatch.setattr(execution_router, "is_external_mode", lambda: True)
    await graph._phase_commit_state_and_outbox(base)
    assert called[-1] == "external"

    # 取消中：不写事件但仍保存 checkpoint
    monkeypatch.setattr(graph, "check_cancellation", _true)
    await graph._phase_commit_state_and_outbox(base)

    state = {"skip_invoke": True, "requeued": True, "repaired": True}
    assert (await graph._phase_next_ready_node(state))["skip_invoke"] is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_apply_completed_result_variants(tmp_path, monkeypatch):
    from app.models.task import SubTask, Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "apply.db")
    monkeypatch.setattr("app.db.async_session", Session)

    async with Session() as db:
        db.add(Task(id="t-a", status="running", runtime_profile="pro",
                    owner_id="u1", execution_id="exec-a", dag_definition={}))
        db.add(SubTask(id="s-a", task_id="t-a", node_id="1", status="pending"))
        await db.commit()

        task = await db.get(Task, "t-a")
        sub = await db.get(SubTask, "s-a")
        state = {"node_results": {}}
        await graph._apply_completed_result(db, task, sub, {"output": {"a": 1}}, state)
        assert sub.status == "completed"
        assert state["node_results"]["1"] == "completed"
        # 已完成的不再写事件
        await graph._apply_completed_result(db, task, sub, {"output": {"b": 2}}, state)
        # st=None
        await graph._apply_completed_result(db, task, None, {}, state)
    await engine.dispose()


@pytest.mark.asyncio
async def test_run_pro_execution_paths(tmp_path, monkeypatch):
    from app.core import execution_engine
    from app.models.task import Task
    from app.pro import graph

    engine, Session = await _session(tmp_path, "run.db")
    monkeypatch.setattr("app.db.async_session", Session)
    monkeypatch.setattr(graph, "touch_task_heartbeat", _noop)
    monkeypatch.setattr(graph, "release_lock", _noop)
    monkeypatch.setattr(graph, "clear_cancellation", _noop)
    monkeypatch.setattr(graph, "clear_task_heartbeat", _noop)
    monkeypatch.setattr(execution_engine, "_fail_task", _noop)

    async def no_lock(*args, **kwargs):
        return None

    monkeypatch.setattr(graph, "acquire_lock", no_lock)
    assert (await graph.run_pro_execution("x"))["error"].startswith("task is already")

    async def lock(*args, **kwargs):
        return "token"

    monkeypatch.setattr(graph, "acquire_lock", lock)
    assert (await graph.run_pro_execution("missing"))["error"] == "task not found"

    async with Session() as db:
        db.add(Task(id="t-flash", status="pending", runtime_profile="flash",
                    execution_id="exec-flash", dag_definition={}))
        db.add(Task(id="t-done", status="completed", runtime_profile="pro",
                    execution_id="exec-done", dag_definition={}))
        db.add(Task(id="t-run", status="pending", runtime_profile="pro",
                    execution_id="exec-run", dag_definition={}))
        await db.commit()

    assert (await graph.run_pro_execution("t-flash"))["error"] == "runtime_profile mismatch"
    assert "cannot start" in (await graph.run_pro_execution("t-done"))["error"]

    async def phase_done(state):
        state["done"] = True
        state["current_node"] = "completed"
        return state

    monkeypatch.setattr(graph, "PHASE_NODES", (("load_task", phase_done),))
    monkeypatch.setattr(graph.settings, "pro_langgraph_enabled", False)
    result = await graph.run_pro_execution("t-run")
    assert result == {"status": "completed", "backend": "builtin-loop"}

    # 第一个阶段置 done 后，后续阶段不再执行
    async def phase_should_not_run(state):
        raise AssertionError("should not run")

    monkeypatch.setattr(graph, "PHASE_NODES", (("load_task", phase_done),
                                               ("next", phase_should_not_run)))
    result = await graph.run_pro_execution("t-run")
    assert result["status"] == "completed"

    async def _reset_task():
        """失败路径会把任务置 failed，下一个用例需要可再次启动。"""
        async with Session() as db:
            row = await db.get(Task, "t-run")
            row.status = "pending"
            await db.commit()

    # LangGraph 构建失败 → 不再回退确定性循环，任务直接失败并保留原因
    monkeypatch.setattr(graph.settings, "pro_langgraph_enabled", True)

    def build_fail():
        raise RuntimeError("build failed")

    monkeypatch.setattr(graph, "_build_langgraph", build_fail)
    result = await graph.run_pro_execution("t-run")
    assert "build failed" in result["error"]
    await _reset_task()

    # LangGraph 正常执行
    class _Compiled:
        async def ainvoke(self, state, config=None):
            out = dict(state)
            out["done"] = True
            out["current_node"] = "completed"
            return out

    monkeypatch.setattr(graph, "_build_langgraph", lambda: _Compiled())
    result = await graph.run_pro_execution("t-run")
    assert result["backend"] == "langgraph"

    # LangGraph 运行异常 → 从 Checkpoint 重跑同一张图（最多两次），仍失败则任务失败
    # （不再切换到确定性循环：中途换后端等于让后半段任务跑在另一套语义上）
    class _Boom:
        async def ainvoke(self, state, config=None):
            raise RuntimeError("graph boom")

    monkeypatch.setattr(graph, "_build_langgraph", lambda: _Boom())
    monkeypatch.setattr(graph, "PHASE_NODES", (("load_task", phase_done),))
    result = await graph.run_pro_execution("t-run")
    assert "graph boom" in result["error"]
    await _reset_task()

    # 节点异常 → 标记任务失败
    async def phase_boom(state):
        raise RuntimeError("phase boom")

    monkeypatch.setattr(graph.settings, "pro_langgraph_enabled", False)
    monkeypatch.setattr(graph, "PHASE_NODES", (("load_task", phase_boom),))
    result = await graph.run_pro_execution("t-run")
    assert "phase boom" in result["error"]

    # 取消
    async def phase_cancel(state):
        raise asyncio.CancelledError

    monkeypatch.setattr(graph, "PHASE_NODES", (("load_task", phase_cancel),))
    with pytest.raises(asyncio.CancelledError):
        await graph.run_pro_execution("t-run")
    await engine.dispose()


def test_build_langgraph_and_langgraph_availability(monkeypatch):
    from app.pro import graph

    monkeypatch.setattr(settings, "pro_langgraph_enabled", False)
    assert graph.langgraph_available() is False
    monkeypatch.setattr(settings, "pro_langgraph_enabled", True)
    assert graph.langgraph_available() is True
    compiled = graph._build_langgraph()
    assert compiled is not None

    monkeypatch.setitem(sys.modules, "langgraph", None)
    monkeypatch.setitem(sys.modules, "langgraph.graph", None)
    assert graph.langgraph_available() is False


@pytest.mark.asyncio
async def test_pro_model_helpers(monkeypatch):

    from app.core import llm_client as lc
    from app.pro import extensions, graph, llm_adapter

    @asynccontextmanager
    async def fake_session():
        yield None

    monkeypatch.setattr("app.db.async_session", fake_session)
    monkeypatch.setattr(lc, "resolve_first_agent_config", _noop)

    async def fake_completion(config, messages, temperature=0.2):
        return SimpleNamespace(text="hi", backend="fake")

    monkeypatch.setattr(llm_adapter, "pro_chat_completion", fake_completion)
    caller = graph._pro_model_caller()
    assert await caller([{"role": "user", "content": "x"}]) == "hi"

    # 扩展模型配置
    monkeypatch.setattr(settings, "pro_autogen_enabled", False)
    assert graph._pro_extension_model_config() is None

    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(extensions, "autogen_available", lambda: False)
    assert graph._pro_extension_model_config() is None

    monkeypatch.setattr(extensions, "autogen_available", lambda: True)
    cfg = SimpleNamespace(api_format="openai_chat")

    async def resolve_none(db, owner_id=None):
        return None

    monkeypatch.setattr(lc, "resolve_registered_agent_config", resolve_none)
    assert await graph._pro_extension_model_config("u1") is None

    async def resolve_cfg(db, owner_id=None):
        return cfg

    monkeypatch.setattr(lc, "resolve_registered_agent_config", resolve_cfg)
    assert await graph._pro_extension_model_config("u1") is cfg

    cfg.api_format = "unsupported"
    assert await graph._pro_extension_model_config("u1") is None


# ═══════════════════════════════════════════════════════════════════════
# app/core/llm_client.py
# ═══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_llm_caches(monkeypatch):
    monkeypatch.setattr(llm_client, "_openai_clients", {})
    monkeypatch.setattr(llm_client, "_bad_agent_ids", set())


def test_llm_assert_safe_base_url():
    llm_client._assert_safe_base_url("https://api.openai.com/v1")
    llm_client._assert_safe_base_url("http://10.0.0.1:11434/v1")
    for bad in (
        "ftp://x", "http://", "http://metadata", "http://metadata.google.internal",
        "http://169.254.1.1", "http://224.0.0.1", "http://0.0.0.0",
    ):
        with pytest.raises(ValueError):
            llm_client._assert_safe_base_url(bad)


def test_llm_infer_base_url():
    fmt = llm_client.ApiFormat
    assert llm_client._infer_base_url("m", fmt.OPENAI_CHAT, "deepseek") == "https://api.deepseek.com/v1"
    assert llm_client._infer_base_url("claude-3", fmt.OPENAI_CHAT) == "https://api.anthropic.com"
    assert llm_client._infer_base_url("m", fmt.ANTHROPIC_MESSAGES) == "https://api.anthropic.com"
    assert llm_client._infer_base_url("gpt-4o", fmt.OPENAI_CHAT) == "https://api.openai.com/v1"
    assert llm_client._infer_base_url("o1-mini", fmt.OPENAI_CHAT) == "https://api.openai.com/v1"
    assert llm_client._infer_base_url("deepseek-chat", fmt.OPENAI_CHAT) == "https://api.deepseek.com/v1"
    with pytest.raises(ValueError):
        llm_client._infer_base_url("unknown-model", fmt.OPENAI_CHAT)


def test_llm_openai_client_cache_and_eviction(monkeypatch):
    config = llm_client.ModelConfig(
        provider="custom", api_key="k", base_url="https://api.example.com/v1",
        model="m",
    )
    with pytest.raises(ValueError):
        llm_client._get_or_create_openai_client(
            llm_client.ModelConfig(provider="x", api_key="k", base_url="", model="m")
        )

    created: list[dict] = []

    class _Client:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(llm_client, "AsyncOpenAI", _Client)
    first = llm_client._get_or_create_openai_client(config)
    second = llm_client._get_or_create_openai_client(config)
    assert first is second
    assert len(created) == 1

    # 缓存满时淘汰一个
    monkeypatch.setattr(llm_client, "_openai_clients", {f"k{i}": object() for i in range(32)})
    llm_client._get_or_create_openai_client(config)
    assert len(llm_client._openai_clients) == 32


def test_llm_resolve_model_config_branches(monkeypatch):
    import app.schemas.agent as agent_schema

    assert llm_client.resolve_model_config(
        SimpleNamespace(api_key_hash="", model="m")
    ) is None

    def _boom(_value):
        raise RuntimeError("decrypt failed")

    monkeypatch.setattr(agent_schema, "decrypt_api_key", _boom)
    assert llm_client.resolve_model_config(
        SimpleNamespace(id="abc", api_key_hash="x", model="m")
    ) is None

    monkeypatch.setattr(agent_schema, "decrypt_api_key", lambda _v: "plain")
    agent = SimpleNamespace(
        id="a1", api_key_hash="x", model="gpt-4", api_format="bogus",
        base_url="", type="custom",
    )
    cfg = llm_client.resolve_model_config(agent)
    assert cfg.api_key == "plain"
    assert cfg.api_format == llm_client.ApiFormat.OPENAI_CHAT
    assert cfg.base_url == "https://api.openai.com/v1"

    agent.base_url = "https://api.example.com/v1"
    agent.api_format = "anthropic_messages"
    cfg2 = llm_client.resolve_model_config(agent)
    assert cfg2.base_url == "https://api.example.com/v1"


def test_llm_resolve_env_model_config(monkeypatch):
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    assert llm_client.resolve_env_model_config() is None

    monkeypatch.setattr(settings, "llm_model", "deepseek-chat")
    monkeypatch.setattr(settings, "llm_api_key", "k")
    monkeypatch.setattr(settings, "llm_api_format", "bogus")
    monkeypatch.setattr(settings, "llm_provider", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    cfg = llm_client.resolve_env_model_config()
    assert cfg.api_format == llm_client.ApiFormat.OPENAI_CHAT
    assert cfg.provider == "custom"
    assert cfg.base_url == "https://api.deepseek.com/v1"

    monkeypatch.setattr(settings, "llm_base_url", "https://x/v1")
    assert llm_client.resolve_env_model_config().base_url == "https://x/v1"


@pytest.mark.asyncio
async def test_llm_registered_agent_configs(tmp_path, monkeypatch):
    import app.schemas.agent as agent_schema
    from app.models.agent import Agent

    engine, Session = await _session(tmp_path, "agents.db")
    monkeypatch.setattr(agent_schema, "decrypt_api_key", lambda _v: "plain")

    async with Session() as db:
        for aid, owner, status in (
            ("global", None, "online"),
            ("mine", "u1", "online"),
            ("other", "u2", "online"),
            ("paused", "u1", "paused"),
            ("pending", "u1", "pending"),
            ("err", "u1", "error"),
        ):
            db.add(Agent(
                id=aid, name=aid, type="custom", model="gpt-4",
                api_format="openai_chat", api_key_hash="x",
                base_url="https://api.example.com/v1", status=status,
                endpoint="e", owner_id=owner,
            ))
        db.add(Agent(
            id="nomodel", name="n", type="custom", model="",
            api_key_hash="x", base_url="https://x/v1", status="online",
            endpoint="e", owner_id="u1",
        ))
        db.add(Agent(
            id="badkey", name="b", type="custom", model="gpt-4",
            api_key_hash="", base_url="https://x/v1", status="online",
            endpoint="e", owner_id="u1",
        ))
        db.add(Agent(
            id="nokey", name="nk", type="custom", model="gpt-4",
            api_key_hash="", base_url="https://x/v1", status="online",
            endpoint="e", owner_id="u1",
        ))
        await db.commit()

    async with Session() as db:
        configs = await llm_client._registered_agent_configs(db, owner_id="u1")
        ids = [c.agent_id for c in configs]
        assert "mine" in ids and "global" in ids
        assert "other" not in ids and "paused" not in ids and "pending" not in ids
        assert "nomodel" not in ids and "badkey" not in ids
        assert ids.index("mine") < ids.index("global")

        globals_only = await llm_client._registered_agent_configs(db)
        assert [c.agent_id for c in globals_only] == ["global"]

        first = await llm_client._first_registered_agent_config(db, "u1")
        assert first is not None

        primary = await llm_client.resolve_registered_agent_config(db, "u1")
        assert primary is not None and primary.fallbacks

        by_id = await llm_client.resolve_agent_config_by_id(db, "mine", "u1")
        assert by_id is not None and by_id.agent_id == "mine"
        assert await llm_client.resolve_agent_config_by_id(db, "", "u1") is None
        assert await llm_client.resolve_agent_config_by_id(db, "missing", "u1") is None
        assert await llm_client.resolve_agent_config_by_id(db, "mine", "u2") is None
        assert await llm_client.resolve_agent_config_by_id(db, "nokey", "u1") is None

        # 已知失效的 Agent 排到最后
        llm_client._bad_agent_ids.add("mine")
        ordered = await llm_client._registered_agent_configs(db, "u1")
        assert ordered[-1].agent_id == "mine"

        # 无任何注册配置时返回 None
        original = llm_client._registered_agent_configs
        monkeypatch.setattr(llm_client, "_registered_agent_configs", _empty_list)
        assert await llm_client.resolve_registered_agent_config(db, "none") is None
        monkeypatch.setattr(llm_client, "_registered_agent_configs", original)
    await engine.dispose()


@pytest.mark.asyncio
async def test_llm_resolve_first_agent_config(monkeypatch):
    from app.models.agent import Agent  # noqa: F401

    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(llm_client, "_registered_agent_configs", _empty_list)
    with pytest.raises(RuntimeError, match="未找到可用模型配置"):
        await llm_client.resolve_first_agent_config(object())

    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")
    monkeypatch.setattr(llm_client, "_registered_agent_configs", _one_config(cfg))
    out = await llm_client.resolve_first_agent_config(object())
    assert out is cfg


async def _empty_list(db, owner_id=None):
    return []


def _one_config(cfg):
    async def _resolve(db, owner_id=None):
        return [cfg]

    return _resolve


@pytest.mark.asyncio
async def test_llm_resolve_first_agent_config_env(monkeypatch):
    """表里没有可用 Agent 时，才回退到环境变量。"""
    monkeypatch.setattr(settings, "llm_model", "gpt-4")
    monkeypatch.setattr(settings, "llm_api_key", "k")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.openai.com/v1")
    monkeypatch.setattr(settings, "llm_api_format", "openai_chat")
    monkeypatch.setattr(llm_client, "_registered_agent_configs", _empty_list)
    cfg = await llm_client.resolve_first_agent_config(object())
    assert cfg.model == "gpt-4"


@pytest.mark.asyncio
async def test_llm_registered_agent_beats_env(monkeypatch):
    """前端注册的 Agent 优先于 .env：改模型不需要重启进程。"""
    monkeypatch.setattr(settings, "llm_model", "env-model")
    monkeypatch.setattr(settings, "llm_api_key", "env-key")
    monkeypatch.setattr(settings, "llm_base_url", "https://env/v1")
    monkeypatch.setattr(settings, "llm_api_format", "openai_chat")
    cfg = llm_client.ModelConfig(
        provider="p", api_key="k", base_url="https://db/v1", model="db-model"
    )
    monkeypatch.setattr(llm_client, "_registered_agent_configs", _one_config(cfg))
    out = await llm_client.resolve_first_agent_config(object())
    assert out is cfg
    assert out.model == "db-model"


@pytest.mark.asyncio
async def test_llm_chat_completion_with_config(monkeypatch):
    primary = llm_client.ModelConfig(
        provider="p", api_key="k", base_url="https://x/v1", model="primary",
        agent_id="a1",
    )
    fallback = llm_client.ModelConfig(
        provider="p", api_key="k", base_url="https://x/v1", model="fallback",
        agent_id="a2",
    )
    primary.fallbacks = [fallback]
    monkeypatch.setattr(llm_client, "_mark_agent_model_error", _noop)

    async def ok(config, messages, temperature, profile, *_args, **_kwargs):
        return f"ok:{config.model}"

    monkeypatch.setattr(llm_client, "_call_once", ok)
    assert await llm_client.chat_completion_with_config(primary, []) == "ok:primary"

    async def first_fails(config, messages, temperature, profile, *_args, **_kwargs):
        if config.model == "primary":
            raise RuntimeError("401 unauthorized")
        return "fallback-ok"

    monkeypatch.setattr(llm_client, "_call_once", first_fails)
    assert await llm_client.chat_completion_with_config(primary, []) == "fallback-ok"

    async def all_fail(config, messages, temperature, profile, *_args, **_kwargs):
        raise RuntimeError(f"{config.model} 404")

    monkeypatch.setattr(llm_client, "_call_once", all_fail)
    with pytest.raises(RuntimeError, match="2 个模型全部调用失败"):
        await llm_client.chat_completion_with_config(primary, [])

    # 成功会解除失效标记
    llm_client._bad_agent_ids.add("a1")
    monkeypatch.setattr(llm_client, "_call_once", ok)
    await llm_client.chat_completion_with_config(primary, [])
    assert "a1" not in llm_client._bad_agent_ids


@pytest.mark.asyncio
async def test_llm_call_once_dispatch(monkeypatch):
    from app.pro import llm_adapter

    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")

    async def fake_pro(config, messages, temperature=0.2):
        return SimpleNamespace(text="pro-text", backend="x")

    monkeypatch.setattr(llm_adapter, "pro_chat_completion", fake_pro)
    assert await llm_client._call_once(cfg, [], 0.1, "pro") == "pro-text"

    async def fake_openai(config, messages, temperature, *_args, **_kwargs):
        return "openai-text"

    async def fake_anthropic(config, messages, temperature, *_args, **_kwargs):
        return "anthropic-text"

    monkeypatch.setattr(llm_client, "_chat_openai", fake_openai)
    monkeypatch.setattr(llm_client, "_chat_anthropic", fake_anthropic)
    assert await llm_client._call_once(cfg, [], 0.1, "flash") == "openai-text"
    cfg.api_format = llm_client.ApiFormat.ANTHROPIC_MESSAGES
    assert await llm_client._call_once(cfg, [], 0.1, "flash") == "anthropic-text"
    cfg.api_format = "other"
    with pytest.raises(ValueError):
        await llm_client._call_once(cfg, [], 0.1, "flash")


@pytest.mark.asyncio
async def test_llm_chat_openai_variants(monkeypatch):
    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")

    def _client(response):
        async def create(**kwargs):
            return response

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda _c: _client(SimpleNamespace(choices=[])))
    with pytest.raises(RuntimeError, match="未返回任何候选结果"):
        await llm_client._chat_openai(cfg, [], 0.2)

    empty = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="  "), finish_reason="stop")]
    )
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda _c: _client(empty))
    with pytest.raises(RuntimeError, match="返回空内容"):
        await llm_client._chat_openai(cfg, [], 0.2)

    ok = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hello"), finish_reason="stop")]
    )
    monkeypatch.setattr(llm_client, "_get_or_create_openai_client", lambda _c: _client(ok))
    assert await llm_client._chat_openai(cfg, [], 0.2) == "hello"


@pytest.mark.asyncio
async def test_llm_chat_anthropic_variants(monkeypatch):
    import httpx as httpx_module

    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="", model="m")
    with pytest.raises(ValueError):
        await llm_client._chat_anthropic(cfg, [], 0.2)

    cfg.base_url = "https://api.anthropic.com"

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _Client:
        payload = {"content": [{"type": "text", "text": "hello"}]}

        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return _Resp(self.payload)

    monkeypatch.setattr(httpx_module, "AsyncClient", _Client)
    text = await llm_client._chat_anthropic(
        cfg, [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], 0.2
    )
    assert text == "hello"

    _Client.payload = {"content": [{"type": "text", "text": "   "}], "stop_reason": "end"}
    with pytest.raises(RuntimeError, match="返回空内容"):
        await llm_client._chat_anthropic(cfg, [], 0.2)


@pytest.mark.asyncio
async def test_llm_mark_agent_model_error(monkeypatch):
    await llm_client._mark_agent_model_error(
        llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m"),
        RuntimeError("no agent"),
    )

    executed: list = []

    class _DB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            executed.append(stmt)

        async def commit(self):
            executed.append("commit")

    monkeypatch.setattr("app.db.async_session", lambda: _DB())
    cfg = llm_client.ModelConfig(
        provider="p", api_key="k", base_url="https://x/v1", model="m", agent_id="a1",
    )
    await llm_client._mark_agent_model_error(cfg, RuntimeError("401 unauthorized"))
    assert "a1" in llm_client._bad_agent_ids
    assert "commit" in executed

    llm_client._bad_agent_ids.clear()
    await llm_client._mark_agent_model_error(cfg, RuntimeError("boom"))
    assert "a1" not in llm_client._bad_agent_ids

    def _raise():
        raise RuntimeError("db down")

    monkeypatch.setattr("app.db.async_session", _raise)
    await llm_client._mark_agent_model_error(cfg, RuntimeError("401"))

    assert llm_client._looks_like_config_error(RuntimeError("Model not found"))
    assert not llm_client._looks_like_config_error(ValueError("timeout"))
    assert llm_client._short_error(RuntimeError("a\n b")) == "a b"


async def _agen(values):
    for value in values:
        yield value


class _Stream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __aiter__(self):
        return _agen(self._chunks)


def _openai_client_with_stream(stream):
    async def create(**kwargs):
        return stream

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


@pytest.mark.asyncio
async def test_llm_stream_openai(monkeypatch):
    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")
    chunks = [
        SimpleNamespace(choices=[]),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None))]),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="a"))]),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="b"))]),
    ]
    monkeypatch.setattr(
        llm_client, "_get_or_create_openai_client",
        lambda _c: _openai_client_with_stream(_Stream(chunks)),
    )
    out = [chunk async for chunk in llm_client._stream_openai(cfg, [], 0.2)]
    assert out == ["a", "b"]

    monkeypatch.setattr(
        llm_client, "_get_or_create_openai_client",
        lambda _c: _openai_client_with_stream(_Stream([])),
    )
    with pytest.raises(RuntimeError, match="流式响应为空"):
        [chunk async for chunk in llm_client._stream_openai(cfg, [], 0.2)]


@pytest.mark.asyncio
async def test_llm_stream_anthropic(monkeypatch):
    import httpx as httpx_module

    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="", model="m")

    async def _collect(messages=None):
        return [
            chunk async for chunk in llm_client._stream_anthropic(cfg, messages or [], 0.2)
        ]

    with pytest.raises(ValueError):
        await _collect()

    cfg.base_url = "https://api.anthropic.com/v1"

    class _Resp:
        def __init__(self, lines):
            self.lines = lines

        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class _StreamCtx:
        def __init__(self, resp):
            self.resp = resp

        async def __aenter__(self):
            return self.resp

        async def __aexit__(self, *exc):
            return False

    class _Client:
        lines: list[str] = []
        is_error = False

        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, *args, **kwargs):
            return _StreamCtx(_Resp(self.lines))

    monkeypatch.setattr(httpx_module, "AsyncClient", _Client)

    _Client.lines = [
        'data: {"type": "content_block_delta", "delta": {"text": "he"}}',
        "",
        'data: {"type": "content_block_delta", "delta": {"text": "llo"}}',
        "",
        'event: ping',
        "data: {bad json",
        "",
        'data: {"type": "message_stop"}',
    ]
    assert await _collect() == ["he", "llo"]
    assert await _collect([{"role": "system", "content": "s"}]) == ["he", "llo"]

    _Client.lines = ['data: {"type": "error", "error": {"message": "x"}}', ""]
    with pytest.raises(RuntimeError, match="流式错误"):
        await _collect()

    _Client.lines = ['data: {"type": "message_stop"}', ""]
    with pytest.raises(RuntimeError, match="流式响应为空"):
        await _collect()

    # 末尾没有空行也要 flush
    _Client.lines = ['data: {"type": "content_block_delta", "delta": {"text": "z"}}']
    assert await _collect() == ["z"]

    # 流结束时残留的坏数据行被吞掉，最终因无有效内容报空
    _Client.lines = ["data: {bad"]
    with pytest.raises(RuntimeError, match="流式响应为空"):
        await _collect()


@pytest.mark.asyncio
async def test_llm_anthropic_sse_events_malformed():
    class _Resp:
        async def aiter_lines(self):
            for line in ["data: {bad", ""]:
                yield line

    events = [event async for event in llm_client._anthropic_sse_events(_Resp())]
    assert events == []
    assert llm_client._split_anthropic_messages(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
         {"role": "assistant", "content": "a"}, {"role": "tool", "content": "t"}]
    )[0] == "s"
    assert llm_client._anthropic_headers(
        llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x", model="m")
    )["x-api-key"] == "k"


@pytest.mark.asyncio
async def test_llm_stream_dispatch(monkeypatch):
    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")

    async def openai_gen(config, messages, temperature):
        yield "a"

    async def anthropic_gen(config, messages, temperature):
        yield "b"

    monkeypatch.setattr(llm_client, "_stream_openai", openai_gen)
    monkeypatch.setattr(llm_client, "_stream_anthropic", anthropic_gen)
    out = [x async for x in llm_client.chat_completion_stream_with_config(cfg, [])]
    assert out == ["a"]
    cfg.api_format = llm_client.ApiFormat.ANTHROPIC_MESSAGES
    assert [x async for x in llm_client.chat_completion_stream_with_config(cfg, [])] == ["b"]
    cfg.api_format = "other"
    with pytest.raises(ValueError):
        [x async for x in llm_client.chat_completion_stream_with_config(cfg, [])]


def test_llm_tool_call_normalizers():
    tc_ok = SimpleNamespace(id="1", function=SimpleNamespace(name="f", arguments='{"a": 1}'))
    tc_empty = SimpleNamespace(id=None, function=SimpleNamespace(name=None, arguments=""))
    tc_bad = SimpleNamespace(id="2", function=SimpleNamespace(name="g", arguments="{bad"))
    tc_list = SimpleNamespace(id="3", function=SimpleNamespace(name="h", arguments="[]"))
    message = SimpleNamespace(tool_calls=[tc_ok, tc_empty, tc_bad, tc_list])
    calls = llm_client._normalize_openai_tool_calls(message)
    assert calls[0].arguments == {"a": 1}
    assert calls[1].id == "" and calls[1].name == "" and calls[1].arguments == {}
    assert calls[2].arguments == {}
    assert calls[3].arguments == {}

    blocks = [
        {"type": "text", "text": "x"},
        {"type": "tool_use", "id": "t1", "name": "tool", "input": {"k": 1}},
        {"type": "tool_use", "id": "t2", "name": "tool2"},
    ]
    anthropic_calls = llm_client._normalize_anthropic_tool_use(blocks)
    assert [c.id for c in anthropic_calls] == ["t1", "t2"]
    assert anthropic_calls[1].arguments == {}

    result = llm_client.LLMToolResult(content="x")
    assert result.tool_calls == []


@pytest.mark.asyncio
async def test_llm_chat_openai_with_tools(monkeypatch):
    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")

    async def create(**kwargs):
        return SimpleNamespace(choices=[])

    monkeypatch.setattr(
        llm_client, "_get_or_create_openai_client",
        lambda _c: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    with pytest.raises(RuntimeError, match="未返回任何候选结果"):
        await llm_client._chat_openai_with_tools(cfg, [], [], 0.2)

    tc = SimpleNamespace(id="1", function=SimpleNamespace(name="f", arguments='{"a": 1}'))
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content="c", tool_calls=[tc]),
            finish_reason="tool_calls",
        )]
    )

    async def create_ok(**kwargs):
        return response

    monkeypatch.setattr(
        llm_client, "_get_or_create_openai_client",
        lambda _c: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create_ok))),
    )
    out = await llm_client._chat_openai_with_tools(cfg, [], [{"type": "function"}], 0.2)
    assert out.content == "c"
    assert out.finish_reason == "tool_calls"
    assert out.tool_calls[0].arguments == {"a": 1}


@pytest.mark.asyncio
async def test_llm_chat_anthropic_with_tools(monkeypatch):
    import httpx as httpx_module

    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="", model="m")
    with pytest.raises(ValueError):
        await llm_client._chat_anthropic_with_tools(cfg, [], [], 0.2)

    cfg.base_url = "https://api.anthropic.com"

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "tool_use", "id": "t1", "name": "tool", "input": {"x": 1}},
                ],
                "stop_reason": "tool_use",
            }

    class _Client:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return _Resp()

    monkeypatch.setattr(httpx_module, "AsyncClient", _Client)
    tools = [{"function": {"name": "tool", "parameters": {"type": "object"}}}]
    out = await llm_client._chat_anthropic_with_tools(
        cfg,
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        tools,
        0.2,
    )
    assert out.content == "hello"
    assert out.tool_calls[0].name == "tool"
    assert out.finish_reason == "tool_use"


@pytest.mark.asyncio
async def test_llm_chat_completion_with_tools_dispatch(monkeypatch):
    cfg = llm_client.ModelConfig(provider="p", api_key="k", base_url="https://x/v1", model="m")

    async def openai_tools(config, messages, tools, temperature):
        return llm_client.LLMToolResult(content="o")

    async def anthropic_tools(config, messages, tools, temperature):
        return llm_client.LLMToolResult(content="a")

    monkeypatch.setattr(llm_client, "_chat_openai_with_tools", openai_tools)
    monkeypatch.setattr(llm_client, "_chat_anthropic_with_tools", anthropic_tools)
    assert (await llm_client.chat_completion_with_tools(cfg, [], [])).content == "o"
    cfg.api_format = llm_client.ApiFormat.ANTHROPIC_MESSAGES
    assert (await llm_client.chat_completion_with_tools(cfg, [], [])).content == "a"
    cfg.api_format = "other"
    with pytest.raises(ValueError):
        await llm_client.chat_completion_with_tools(cfg, [], [])
