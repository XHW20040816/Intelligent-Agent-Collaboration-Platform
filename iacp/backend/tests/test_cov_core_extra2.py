"""核心调度 / 解析 / 审计模块的边界分支覆盖。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core import agent_discovery, agent_race, agent_scheduler, audit, output_parsing, project_manifest
from app.core.time_utils import utcnow
from app.db import async_session, engine

# ─── 审计 ────────────────────────────────────────────────────────────


def test_audit_parse_target_and_utcnow():
    # 时间统一走 time_utils.utcnow()（naive UTC），audit 不再自带实现
    assert utcnow().tzinfo is None
    assert audit.parse_target("/not-api/users") == ("", "")
    assert audit.parse_target("/api/v1/users/u1/status") == ("users", "u1")
    assert audit.parse_target("/api/v1/users") == ("users", "")


@pytest.mark.asyncio
async def test_audit_list_logs_filters():
    async with async_session() as db:
        result = await audit.list_logs(
            db, action="POST users", target_type="users", actor_id="nobody"
        )
        assert result["total"] == 0
        assert result["items"] == []
    await engine.dispose()


class _BrokenClientRequest:
    method = "POST"
    headers = {"x-request-id": "rid"}
    url = SimpleNamespace(path="/api/v1/users/u1/status")
    state = SimpleNamespace(user={"id": "u1", "username": "demo", "role": "user"})

    @property
    def client(self):
        raise RuntimeError("没有对端地址")


class _Request:
    def __init__(self, path="/api/v1/users/u1", method="POST", user=None, headers=None):
        self.method = method
        self.headers = headers or {}
        self.url = SimpleNamespace(path=path)
        self.state = SimpleNamespace(user=user)
        self.client = SimpleNamespace(host="10.0.0.1")


def test_audit_schedule_from_request_guards(monkeypatch):
    spawned: list = []
    monkeypatch.setattr(audit, "_spawn_background", lambda coro: spawned.append(coro))

    audit.schedule_from_request(_Request(user=None), SimpleNamespace(status_code=200))
    audit.schedule_from_request(
        _Request(path="/api/v1/users", method="GET", user={"id": "u"}),
        SimpleNamespace(status_code=200),
    )
    audit.schedule_from_request(
        _Request(path="/api/v1/auth/login", user={"id": "u"}),
        SimpleNamespace(status_code=200),
    )
    audit.schedule_from_request(
        _Request(path="/metrics", user={"id": "u"}),
        SimpleNamespace(status_code=200),
    )
    assert spawned == []

    user = {"id": "u1", "username": "demo", "role": "user"}
    audit.schedule_from_request(_Request(user=user), SimpleNamespace(status_code=201))
    audit.schedule_from_request(
        _Request(user=user, headers={"x-real-ip": "8.8.8.8"}),
        SimpleNamespace(status_code=200),
    )
    assert len(spawned) == 2
    for coro in spawned:
        coro.close()

    # 取 IP 时抛异常要被吞掉并继续写审计
    audit.schedule_from_request(_BrokenClientRequest(), SimpleNamespace(status_code=200))
    assert len(spawned) == 3
    spawned[-1].close()


# ─── Agent 语义检索 ──────────────────────────────────────────────────


def test_agent_discovery_requires_faiss(monkeypatch):
    real_import = __import__

    def _fake_import(name, *args, **kwargs):
        if name == "faiss":
            raise ImportError("no faiss")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    with pytest.raises(RuntimeError):
        agent_discovery._get_faiss()


def test_agent_discovery_search_filters(monkeypatch):
    class _Index:
        def search(self, query_vec, k):
            return [[0.9, 0.8, 0.7]], [[0, 9, 1]]

    class _Model:
        def encode(self, texts, normalize_embeddings=True):
            return SimpleNamespace(astype=lambda dtype: [[0.1, 0.2]])

    monkeypatch.setattr(agent_discovery, "_index", _Index())
    monkeypatch.setattr(agent_discovery, "_agent_ids", ["a", "b"])
    monkeypatch.setattr(agent_discovery, "_get_model", lambda: _Model())

    # 越界索引被跳过、无效候选被过滤、top_k 截断
    assert agent_discovery.search_agents("x", top_k=1) == [("a", 0.9)]
    assert agent_discovery.search_agents("x", top_k=5, valid_ids={"b"}) == [("b", 0.7)]
    # 有效候选大半不在索引 → 判定索引陈旧
    assert agent_discovery.search_agents("x", valid_ids={"z1", "z2", "a"}) == []

    agent_discovery.build_index([])
    assert agent_discovery.search_agents("x") == []


# ─── Agent 竞速 ──────────────────────────────────────────────────────


def test_race_signature_and_merge_conflicts():
    assert agent_race._signature(None) == ""
    best = agent_race.RaceCandidate(
        "a", {"files": {"x.py": "1", "y.py": "2"}, "warnings": ["w1"]}, True
    )
    other = agent_race.RaceCandidate(
        "b", {"files": {"x.py": "9", "z.py": "3"}, "warnings": ["w1", "w2"]}, True
    )
    merged, conflicts = agent_race._merge_outputs(best, [best, other])
    assert merged["files"]["x.py"] == "1"
    assert merged["files"]["z.py"] == "3"
    assert merged["warnings"] == ["w1", "w2"]
    assert conflicts and conflicts[0]["path"] == "x.py"


@pytest.mark.asyncio
async def test_race_requires_two_candidates():
    async def _dispatch(_):  # pragma: no cover - 不会执行
        return {}

    async def _validate(*_):  # pragma: no cover
        return SimpleNamespace(passed=True, warnings=[])

    with pytest.raises(ValueError):
        await agent_race.run_race(["a"], _dispatch, _validate)


@pytest.mark.asyncio
async def test_race_timeout_and_dispatch_error():
    async def _slow(_):
        await asyncio.sleep(1)
        return {"code": "late"}

    async def _ok(agent_id):
        if agent_id == "bad":
            raise RuntimeError("boom")
        return {"code": "ok"}

    async def _validate(agent_id, output):
        return SimpleNamespace(passed=True, warnings=[])

    with pytest.raises(agent_race.RaceNoConsensus):
        await agent_race.run_race(["a", "b"], _slow, _validate, timeout=0.01)

    result = await agent_race.run_race(["bad", "good"], _ok, _validate)
    assert result.winner_id == "good"
    assert result.passed_count == 1
    assert any(c.error for c in result.candidates)


# ─── 调度评分 ────────────────────────────────────────────────────────


def test_scheduler_capacity_and_version(monkeypatch):
    agent = SimpleNamespace(
        id="a",
        capabilities=[
            {"capacity": "bad"},
            {"capacity": 3},
            {"runtime_version": "v2.1.0"},
        ],
        status="idle",
    )
    assert agent_scheduler.capacity_of(agent) == 3
    assert agent_scheduler.runtime_version_of(agent) == "v2.1.0"
    assert agent_scheduler._parse_version("v1.x.3") == (1, 0, 3)
    assert agent_scheduler.supports_version(agent, "1.0") is True
    assert agent_scheduler.supports_version(agent, "9.0") is False
    assert agent_scheduler.supports_version(agent, None) is True
    no_version = SimpleNamespace(id="b", capabilities=[], status="idle")
    assert agent_scheduler.supports_version(no_version, "9") is True

    monkeypatch.setattr(
        agent_scheduler,
        "_parse_version",
        lambda value: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert agent_scheduler.supports_version(agent, "1.0") is False


def test_scheduler_load_and_rank():
    busy = SimpleNamespace(
        id="busy", status="busy", capabilities=[{"capacity": 2}], last_heartbeat=None
    )
    idle = SimpleNamespace(
        id="idle",
        status="idle",
        capabilities=[],
        last_heartbeat=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    paused = SimpleNamespace(id="paused", status="paused", capabilities=[], last_heartbeat=None)
    assert agent_scheduler.load_of(busy) == 1
    assert agent_scheduler.load_of(busy, {"busy": 2}) == 2
    ranked = agent_scheduler.rank_candidates(
        [busy, idle, paused],
        semantic_scores={"busy": 0.9, "idle": 0.8},
        success_rates={"idle": 0.9},
    )
    assert [a.id for a in ranked][0] in {"idle", "busy"}
    assert paused not in ranked


# ─── 项目清单 ────────────────────────────────────────────────────────


def test_manifest_normalize_and_conflicts():
    parsed = {
        "project_spec": {
            "language": " Python ",
            "file_tree": ["a.py", {"bad": 1}],
            "entry_points": ["main.py"],
            "layout": "src",
        },
        "constraints": {"framework": "fastapi"},
        "subtasks": [
            "not-a-dict",
            {"files": ["b.py", 3]},
        ],
    }
    spec = project_manifest.normalize_project_spec(parsed)
    assert spec["language"] == "python"
    assert spec["framework"] == "fastapi"
    assert "a.py" in spec["file_tree"] and "b.py" in spec["file_tree"]
    assert "main.py" in spec["file_tree"]

    subtasks = [
        {"node_id": "n1", "files": ["a.py", "shared.py"]},
        {"node_id": "n2", "files": ["shared.py"]},
        "skip-me",
        {"node_id": "n3", "files": [3]},
    ]
    owners = project_manifest.file_owners(subtasks)
    assert owners["shared.py"] == ["n1", "n2"]
    assert project_manifest.conflict_files(subtasks) == {"shared.py": ["n1", "n2"]}
    assert project_manifest.undecided_files(spec, subtasks)


def test_manifest_merge_requirements_and_package_json():
    old = "# deps\nfastapi==0.1\n\n--index-url https://x\nPyJWT>=2"
    new = "fastapi==0.2\nPyJWT>=3\n--index-url https://x\nrequests"
    merged = project_manifest.merge_requirements(old, new)
    assert "fastapi==0.1" in merged and "fastapi==0.2" not in merged
    assert merged.count("--index-url") == 1
    assert "requests" in merged

    old_json = '{"dependencies": {"a": "1"}, "tags": ["x"], "name": "old"}'
    new_json = '{"dependencies": {"b": "2"}, "tags": ["x", "y"], "name": "new"}'
    merged_json = project_manifest.merge_package_json(old_json, new_json)
    assert '"b": "2"' in merged_json and '"a": "1"' in merged_json
    assert '"y"' in merged_json and '"name": "new"' in merged_json
    # 非法 JSON / 非对象
    assert project_manifest.merge_package_json("not json", new_json) == new_json
    assert project_manifest.merge_package_json("[1]", new_json) == new_json
    assert (
        project_manifest.merge_dependency_file("pkg/requirements.txt", "a", "b") == "b\n"
        or "b" in project_manifest.merge_dependency_file("pkg/requirements.txt", "a", "b")
    )
    assert project_manifest.merge_dependency_file("main.py", "old", "new") == "new"


def test_manifest_validate_project_files():
    files = {
        "app/main.py": "from app.core import x\n",
        "app/core.py": "",
    }
    result = project_manifest.validate_project_files(files, "python", ["missing.py"])
    assert result["file_count"] == 2
    assert result["warnings"]
    bad = {"app/main.py": "from app.nope import y\n", "app/__init__.py": ""}
    result = project_manifest.validate_project_files(bad, "python")
    assert result["ok"] is False


# ─── 输出解析 ────────────────────────────────────────────────────────


def test_output_parsing_marker_and_branches():
    raw = "说明\n\n### file: a.py\nprint(1)\n### file: b.py\nprint(2)\n"
    parsed = output_parsing._parse_output(raw, "code_agent")
    assert parsed["files"]["a.py"] == "print(1)"
    assert parsed["files"]["b.py"] == "print(2)"

    assert output_parsing._json_output('["not", "object"]') is None

    fenced = "前言\n```python\n# file: x.py\nprint(3)\n```\n"
    parsed = output_parsing._parse_output(fenced, "test_agent")
    assert parsed["files"]["x.py"] == "print(3)"

    marked = "```python\n### file: y.py\nprint(4)\n```"
    assert output_parsing._parse_output(marked, "code_agent")["files"]["y.py"] == "print(4)"

    # 无文件标记的多代码块：首个为主代码，其余按序号命名
    multi = "```python\nprint(1)\n```\n```python\nprint(2)\n```"
    out = output_parsing._parse_output(multi, "code_agent")
    assert "code_1.py" in out["files"]

    with pytest.raises(output_parsing.MalformedAgentOutput):
        output_parsing._parse_output('```json\n{"files": ', "code_agent")
