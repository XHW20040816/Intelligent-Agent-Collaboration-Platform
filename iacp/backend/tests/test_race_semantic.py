"""竞速合并的语义级冲突判定、回滚策略与成本护栏。"""
from decimal import Decimal

import pytest

from app.core.agent_race import (
    RaceResult,
    budget_allows_race,
    classify_file_conflict,
    rollback_recommended,
    run_race,
)


def _cand(agent_id: str, output: dict, passed: bool = True):
    from app.core.agent_race import RaceCandidate

    return RaceCandidate(agent_id, output, passed, 0, "")


def test_classify_identical_is_not_conflict():
    result = classify_file_conflict("print(1)\n", "print(1)\n", "a.py")
    assert result["kind"] == "identical" and result["mergeable"] is True


def test_classify_disjoint_symbols_mergeable():
    winner = "def alpha():\n    return 1\n"
    other = "def beta():\n    return 2\n"
    result = classify_file_conflict(winner, other, "mod.py")
    assert result["kind"] == "symbol_disjoint"
    assert result["mergeable"] is True
    assert "def:beta" in result["other_only"]


def test_classify_same_symbol_different_body_is_hard_conflict():
    winner = "def alpha():\n    return 1\n"
    other = "def alpha():\n    return 2\n"
    result = classify_file_conflict(winner, other, "mod.py")
    assert result["kind"] == "symbol_overlap"
    assert result["mergeable"] is False
    assert result["symbols"] == ["def:alpha"]


def test_classify_non_python_small_patch_is_mergeable():
    winner = '{\n  "a": 1\n}\n'
    other = '{\n  "a": 2\n}\n'
    result = classify_file_conflict(winner, other, "config.json")
    assert result["kind"] == "text_patchable"
    assert result["ranges"]


def test_classify_non_python_full_rewrite_is_divergent():
    winner = "line1\nline2\nline3\n"
    other = "totally different\n" * 60
    result = classify_file_conflict(winner, other, "notes.md")
    assert result["kind"] == "text_divergent"
    assert result["mergeable"] is False


@pytest.mark.asyncio
async def test_run_race_records_semantic_kind():
    async def dispatch(agent_id):
        return {"files": {"svc.py": "def alpha():\n    return 1\n" if agent_id == "a1"
                          else "def alpha():\n    return 2\n"}}

    async def validate(_aid, _out):
        class _R:
            passed = True
            warnings: list = []

        return _R()

    result = await run_race(["a1", "a2"], dispatch, validate, min_agree=1)
    assert len(result.file_conflicts) == 1
    assert result.file_conflicts[0]["kind"] == "symbol_overlap"
    assert result.file_conflicts[0]["mergeable"] is False


def test_rollback_recommended_only_under_rollback_policy():
    conflict = {"kind": "symbol_overlap"}
    result = RaceResult(output={}, winner_id="a1", file_conflicts=[conflict])
    assert rollback_recommended(result, "accept_winner") is False
    assert rollback_recommended(result, "rollback") is True

    mergeable = RaceResult(output={}, winner_id="a1", file_conflicts=[{"kind": "symbol_disjoint"}])
    assert rollback_recommended(mergeable, "rollback") is False


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeDB:
    def __init__(self, avg):
        self._avg = avg

    async def execute(self, _stmt):
        return _Result(self._avg)


@pytest.mark.asyncio
async def test_budget_guard_blocks_when_remaining_below_extra_cost(monkeypatch):
    from app.services import usage_meter

    async def _state(_db, _owner):
        return usage_meter.BudgetState("o1", Decimal("10"), Decimal("9.6"), Decimal("0.4"), True)

    monkeypatch.setattr(usage_meter, "budget_state", _state)
    allowed, reason = await budget_allows_race(_FakeDB(0.5), "o1", 3)
    assert allowed is False and "remaining" in reason


@pytest.mark.asyncio
async def test_budget_guard_allows_without_limit_or_history(monkeypatch):
    from app.services import usage_meter

    async def _unlimited(_db, _owner):
        return usage_meter.BudgetState("o1", None, Decimal("3"), None, True)

    monkeypatch.setattr(usage_meter, "budget_state", _unlimited)
    assert (await budget_allows_race(_FakeDB(1.0), "o1", 4))[0] is True

    async def _limited(_db, _owner):
        return usage_meter.BudgetState("o1", Decimal("10"), Decimal("9"), Decimal("1"), True)

    monkeypatch.setattr(usage_meter, "budget_state", _limited)
    # 没有历史用量（avg=None）时不阻塞
    assert (await budget_allows_race(_FakeDB(None), "o1", 4))[0] is True
