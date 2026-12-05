"""第 36 轮：负载感知调度、并行竞速归并、兜底模板注册表。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.agents import _validate_llm_base_url
from app.core.agent_race import RaceNoConsensus, run_race
from app.core.agent_scheduler import rank_candidates, score_agent


def test_llm_base_url_blocks_metadata_and_non_http():
    with pytest.raises(HTTPException):
        _validate_llm_base_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(HTTPException):
        _validate_llm_base_url("file:///etc/passwd")
    # 公网厂商与本地 Ollama 都应放行
    _validate_llm_base_url("https://api.deepseek.com")
    _validate_llm_base_url("http://127.0.0.1:11434")


def _agent(kid, status="online", heartbeat_age=5, capacity=1):
    return SimpleNamespace(
        id=kid,
        status=status,
        capabilities=[{"capacity": capacity}] if capacity != 1 else [],
        last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=heartbeat_age),
    )


def test_rank_prefers_less_loaded_agent():
    a = _agent("a", status="busy")
    b = _agent("b", status="online")
    ranked = rank_candidates([a, b], {"a": 0.9, "b": 0.8})
    assert ranked[0].id == "b"


def test_rank_keeps_semantic_when_load_equal():
    a = _agent("a")
    b = _agent("b")
    ranked = rank_candidates([a, b], {"a": 0.9, "b": 0.5})
    assert ranked[0].id == "a"


def test_success_rate_changes_rank():
    a = _agent("a")
    b = _agent("b")
    rates = {"a": 0.2, "b": 0.9}
    assert rank_candidates([a, b], {"a": 0.6, "b": 0.6}, success_rates=rates)[0].id == "b"
    assert rank_candidates([a, b], {"a": 0.9, "b": 0.6}, success_rates=rates)[0].id == "a"


def test_stale_heartbeat_penalized():
    fresh = _agent("fresh", heartbeat_age=5)
    stale = _agent("stale", heartbeat_age=600)
    assert score_agent(fresh, 0.5) > score_agent(stale, 0.5)


def test_capacity_reduces_load_penalty():
    a = _agent("a", status="busy", capacity=2)
    b = _agent("b", status="busy", capacity=1)
    assert score_agent(a, 0.5) > score_agent(b, 0.5)


@pytest.mark.asyncio
async def test_race_majority_and_choose_best():
    outputs = {"a1": {"code": "print(1)"}, "a2": {"code": "print(2)"}}

    async def dispatch(agent_id):
        return outputs[agent_id]

    async def validate(agent_id, output):
        # 两个都通过，a1 无警告，应选 a1
        return SimpleNamespace(
            passed=True,
            warnings=[] if agent_id == "a1" else ["warn"],
        )

    result = await run_race(["a1", "a2"], dispatch, validate, min_agree=2)
    assert result.winner_id == "a1"
    assert result.passed_count == 2
    assert result.conflict is True


@pytest.mark.asyncio
async def test_race_merges_non_conflicting_files():
    outputs = {
        "a1": {"code": "print(1)", "files": {"a.py": "A"}},
        "a2": {"code": "print(2)", "files": {"b.py": "B"}},
    }

    async def dispatch(agent_id):
        return outputs[agent_id]

    async def validate(agent_id, output):
        return SimpleNamespace(passed=True, warnings=[])

    result = await run_race(["a1", "a2"], dispatch, validate, min_agree=2)
    assert result.output["files"] == {"a.py": "A", "b.py": "B"}


@pytest.mark.asyncio
async def test_race_no_consensus_raises():
    async def dispatch(agent_id):
        return {"code": "bad"}

    async def validate(agent_id, output):
        return SimpleNamespace(passed=False, warnings=["schema"])

    with pytest.raises(RaceNoConsensus):
        await run_race(["a1", "a2"], dispatch, validate, min_agree=1)


def test_fallback_registry_generic_type(monkeypatch):
    from app.core import fallback_registry

    monkeypatch.setattr(fallback_registry, "REGISTRY_PATH", "Z:/not-exists.json")
    fallback_registry.reload_templates()
    template = fallback_registry.get_fallback_template("security_agent")
    assert "security_agent" in template
    assert "{description}" in template


def test_fallback_registry_json_override(tmp_path, monkeypatch):
    from app.core import fallback_registry

    path = tmp_path / "prompts.json"
    path.write_text('{"security_agent": "自定义模板 {description}"}', encoding="utf-8")
    monkeypatch.setattr(fallback_registry, "REGISTRY_PATH", str(path))
    fallback_registry.reload_templates()
    assert fallback_registry.get_fallback_template("security_agent").startswith("自定义模板")
    fallback_registry.reload_templates()
