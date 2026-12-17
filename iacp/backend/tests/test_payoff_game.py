"""五类收益与经验博弈：口径、支配性与准入策略的回归用例。

这些用例锁的是"论文里那句结论凭什么成立"：
质量/成本/时延/恢复/稳定五个分量怎么算、支配关系在什么条件下成立、
临界权重怎么解、准入策略在三个分支上给什么结论。
"""
import asyncio
import json

import pytest

from app.pro import orchestration_policy as policy
from app.pro import payoff
from harness import empirical_game as eg


def test_vector_from_run_splits_recovery_from_quality():
    run = {
        "arm": "extension",
        "task_id": "t1",
        "backend": "builtin-debate",
        "rounds": 1,
        "first_pass": False,
        "accepted": True,
        "duration_seconds": 83.281,
        "usage": {"model_calls": 3},
    }
    vec = payoff.vector_from_run(run)
    assert vec.quality == 1.0
    assert vec.recovery == 1.0  # 首轮不过、最终过 → 回路真的救回来了
    assert vec.recovery_defined is True
    assert vec.cost == 3.0
    assert vec.latency == pytest.approx(83.281)
    assert vec.stability == 0.0  # 单次运行测不出稳定性，不许编
    assert vec.meta["stability_scope"] == "batch"


def test_single_call_arm_reports_recovery_as_unmeasured():
    # 单次调用臂的 first_pass 字段缺省 False：照搬会算出"恢复了 100%"的假数
    run = {
        "arm": "baseline_rubric",
        "backend": "baseline-rubric-single-call",
        "first_pass": False,
        "accepted": True,
        "duration_seconds": 28.0,
        "usage": {"model_calls": 2},
    }
    vec = payoff.vector_from_run(run)
    assert vec.recovery == 0.0
    assert vec.recovery_defined is False
    # 未测的恢复项不参与加权，否则单次调用会凭空背一个"恢复 0"的坏分数
    weights = {"quality": 0.0, "cost": 0.0, "latency": 0.0, "recovery": 1.0, "stability": 0.0}
    assert vec.weighted(weights) == pytest.approx(0.0)


def test_vector_from_run_does_not_credit_recovery_for_first_pass_success():
    run = {
        "backend": "builtin-debate",
        "rounds": 1,
        "first_pass": True,
        "accepted": True,
        "duration_seconds": 10,
        "usage": {"model_calls": 1},
    }
    vec = payoff.vector_from_run(run)
    assert vec.quality == 1.0 and vec.recovery == 0.0


def test_weighted_takes_cost_and_latency_negative():
    cheap = payoff.PayoffVector(quality=1.0, cost=1.0, latency=10.0, recovery=1.0)
    pricey = payoff.PayoffVector(quality=1.0, cost=3.0, latency=10.0, recovery=1.0)
    weights = {"quality": 1.0, "cost": 0.5, "latency": 0.0, "recovery": 0.0, "stability": 0.0}
    assert cheap.weighted(weights) == pytest.approx(0.5)
    assert pricey.weighted(weights) == pytest.approx(-0.5)
    assert cheap.weighted(weights) > pricey.weighted(weights)


def test_normalize_batch_divides_by_peak_not_minmax():
    rows = payoff.normalize_batch(
        [
            {"quality": 1.0, "cost": 1.0, "latency": 10.0, "recovery": 0.0, "stability": 0.0},
            {"quality": 1.0, "cost": 4.0, "latency": 20.0, "recovery": 0.0, "stability": 0.0},
        ]
    )
    assert rows[0]["cost"] == 0.25 and rows[1]["cost"] == 1.0
    assert rows[0]["latency"] == 0.5 and rows[1]["latency"] == 1.0


def test_aggregate_is_component_mean():
    rows = [
        payoff.PayoffVector(quality=1.0, cost=1.0, latency=2.0),
        payoff.PayoffVector(quality=0.0, cost=3.0, latency=4.0),
    ]
    out = payoff.aggregate(rows)
    assert out["quality"] == 0.5 and out["cost"] == 2.0 and out["latency"] == 3.0


def _profile(name, quality, cost, latency=10.0, recovery=0.0, stability=0.0, samples=90):
    return eg.Profile(
        name=name,
        actions={"planner": name},
        vector=payoff.PayoffVector(quality, cost, latency, recovery, stability),
        samples=samples,
    )


def test_dominance_strict_when_no_component_worse():
    better = payoff.PayoffVector(quality=1.0, cost=2.0, latency=10.0, recovery=0.0)
    worse = payoff.PayoffVector(quality=1.0, cost=3.0, latency=20.0, recovery=0.0)
    assert eg.dominance(better, worse) == "strict"
    assert eg.dominance(worse, better) is None


def test_dominance_weak_when_tradeoff_only_holds_under_weights():
    # 质量分高但成本也高：任何一组权重都不构成支配，必须报"不可比"
    a = payoff.PayoffVector(quality=1.0, cost=4.0, latency=10.0, recovery=1.0)
    b = payoff.PayoffVector(quality=0.5, cost=1.0, latency=10.0, recovery=0.0)
    assert eg.dominance(a, b) is None
    assert eg.dominance(b, a) is None


def test_best_response_breaks_tie_by_sample_size():
    a = _profile("a", 1.0, 2.0, samples=30)
    b = _profile("b", 1.0, 2.0, samples=90)
    weights = {"quality": 1.0, "cost": 0.0, "latency": 0.0, "recovery": 0.0, "stability": 0.0}
    assert eg.best_response([a, b], weights).name == "b"


def test_epsilon_nash_uses_gap_as_regret():
    best = _profile("loop", 1.0, 3.0)
    other = _profile("single", 1.0, 2.0)
    weights = {"quality": 1.0, "cost": 1.0, "latency": 0.0, "recovery": 0.0, "stability": 0.0}
    ok, gap = eg.epsilon_nash(other, [best, other], 0.01, weights)
    assert ok is True and gap == pytest.approx(0.0)
    ok, gap = eg.epsilon_nash(best, [best, other], 0.01, weights)
    assert ok is False and gap == pytest.approx(1.0)


def test_weight_threshold_is_the_analytic_crossing_point():
    # 质量相同、成本 2 vs 4：任何正成本权重下便宜那臂都更优 → 临界点落在 0
    cheap = payoff.PayoffVector(quality=1.0, cost=2.0, latency=10.0, recovery=0.0)
    pricey = payoff.PayoffVector(quality=1.0, cost=4.0, latency=10.0, recovery=0.0)
    assert eg.weight_threshold(cheap, pricey, "cost") == pytest.approx(0.0)
    # 质量 1 成本 6 vs 质量 0.5 成本 2：质量差 0.5、成本差 4 → 临界权重 0.125
    high_q = payoff.PayoffVector(quality=1.0, cost=6.0, latency=10.0, recovery=0.0)
    low_q = payoff.PayoffVector(quality=0.5, cost=2.0, latency=10.0, recovery=0.0)
    assert eg.weight_threshold(high_q, low_q, "cost") == pytest.approx(0.125)


def test_sensitivity_switches_best_response_across_grid():
    high_q = _profile("loop", 1.0, 6.0)
    low_q = _profile("single", 0.5, 2.0)
    weights = {"quality": 1.0, "latency": 0.0, "recovery": 0.0, "stability": 0.0}
    rows = eg.sensitivity([high_q, low_q], "cost", [0.0, 0.05, 0.2, 1.0], weights)
    picks = [row["best_response"] for row in rows]
    assert picks[0] == "loop" and picks[-1] == "single"


def test_fictitious_play_returns_distribution_summing_to_one():
    table = {
        "loop-a": {"planner": 0.8, "reviewer": 0.4},
        "loop-b": {"planner": 0.7, "reviewer": 0.5},
        "single": {"planner": 0.6, "reviewer": 0.2},
    }
    dist = eg.fictitious_play(table, iterations=50)
    assert set(dist) == {"planner", "reviewer"}
    for role in dist:
        assert sum(dist[role].values()) == pytest.approx(1.0)


def test_nash_report_flags_the_deployed_profile_and_reports_thresholds():
    loop = _profile("extension", 1.0, 3.18, latency=90.0, recovery=0.1, stability=0.03, samples=90)
    single = _profile("baseline_rubric", 1.0, 2.07, latency=60.0, recovery=0.0, stability=0.03, samples=90)
    report = eg.nash_report([loop, single], epsilon=0.02)
    assert report["best_response"] == "baseline_rubric"
    assert any(item["epsilon_nash"] for item in report["profiles"])


@pytest.mark.parametrize(
    ("verifiable", "first_pass", "expected"),
    [
        (False, 0.97, "single"),        # 无信号 + 首轮已够好 → 别编排
        (False, 0.40, "verify_first"),  # 无信号 + 首轮差 → 先补验收，不是先堆智能体
        (True, 0.80, "orchestrate"),    # 有信号 + 首轮 80% → 回路把 20% 的失败救回来
        (True, 0.99, "single"),         # 有信号但几乎不会失败 → 救回收益盖不住成本
    ],
)
def test_decide_three_branches(verifiable, first_pass, expected):
    decision = policy.decide(verifiable=verifiable, predicted_first_pass=first_pass)
    assert decision.action == expected
    assert decision.reasons  # 理由要能直接写进日志/论文，不能只有结论


def test_break_even_cost_weight_is_solved_not_tuned():
    # 20% 失败率、救回率 1.0、多花 1.11 次调用 → 0.2/1.11 ≈ 0.180
    assert policy.break_even_cost_weight(True, 0.80) == pytest.approx(0.18018, rel=1e-4)
    # 没有可验证信号时救回率为 0：无论成本多低都不该编排
    assert policy.break_even_cost_weight(False, 0.20) is None


def test_append_ledger_writes_single_line_json(tmp_path):
    target = tmp_path / "nested" / "payoff.jsonl"
    assert payoff.append_ledger(target, {"task_id": "t1", "quality": 1.0})
    assert payoff.append_ledger(target, {"task_id": "t2", "quality": 0.0})
    lines = target.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["task_id"] == "t1"


def test_ledger_path_reads_env(monkeypatch, tmp_path):
    monkeypatch.setattr(payoff, "ledger_path", payoff.ledger_path)  # 保持真实实现
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    assert payoff.ledger_path() == tmp_path / "ledger.jsonl"


class _FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def all(self):
        return self._rows

    def one(self):
        return self._one


class _FakeDB:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, _stmt):
        return self._results.pop(0)


def test_capture_terminal_payoff_appends_record(monkeypatch, tmp_path):
    import datetime as dt

    target = tmp_path / "payoff.jsonl"
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(target))

    class _Task:
        id = "task-1"
        execution_id = "exec-1"
        runtime_profile = "flash"
        dispatch_attempts = 1
        created_at = dt.datetime(2026, 12, 13, 10, 0, 0)
        updated_at = dt.datetime(2026, 12, 13, 10, 2, 0)

    db = _FakeDB([_FakeResult(rows=[("completed", 3), ("failed", 1)]), _FakeResult(one=(4, 1200, 0.42))])
    record = asyncio.run(payoff.capture_terminal_payoff(db, _Task(), "completed"))
    assert record is not None
    assert record["quality"] == 1.0 and record["quality_detail"] == pytest.approx(0.75)
    assert record["recovery"] == 1.0  # 有失败子任务且被救回
    assert record["latency"] == pytest.approx(120.0)
    saved = json.loads(target.read_text(encoding="utf-8").strip())
    assert saved["task_id"] == "task-1" and saved["amount"] == pytest.approx(0.42)


def test_dominance_weak_when_vectors_are_identical():
    same = payoff.PayoffVector(quality=1.0, cost=2.0, latency=10.0, recovery=0.5)
    assert eg.dominance(same, same) == "weak"


def test_best_response_rejects_empty_set():
    with pytest.raises(ValueError):
        eg.best_response([])


def test_weight_threshold_rejects_unknown_component():
    vec = payoff.PayoffVector(quality=1.0, cost=2.0, latency=10.0)
    with pytest.raises(ValueError):
        eg.weight_threshold(vec, vec, "vibes")


def test_fictitious_play_rejects_empty_table():
    with pytest.raises(ValueError):
        eg.fictitious_play({})


def test_decision_serializes_for_logs():
    decision = policy.decide(verifiable=True, predicted_first_pass=0.8)
    payload = decision.as_dict()
    assert payload["action"] == decision.action
    assert payload["reasons"] == decision.reasons


def test_decide_without_cost_gap_has_no_break_even_point():
    # 编排与单次调用成本相同 → 盈亏平衡点无定义，但策略仍要能给出结论
    params = policy.PolicyParams(calls_single=2.0, calls_orchestrate=2.0)
    decision = policy.decide(verifiable=True, predicted_first_pass=0.8, params=params)
    assert decision.action == "orchestrate"
    assert all("盈亏平衡点" not in reason for reason in decision.reasons)


def test_vector_from_run_tolerates_garbage_rounds():
    run = {"backend": "", "rounds": "n/a", "accepted": False, "duration_seconds": 1, "usage": {}}
    vec = payoff.vector_from_run(run)
    assert vec.recovery_defined is False
    assert vec.as_dict()["quality"] == 0.0


def test_aggregate_of_empty_returns_zero_vector():
    assert payoff.aggregate([]) == dict.fromkeys(payoff.COMPONENTS, 0.0)


def test_capture_terminal_payoff_swallows_db_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "payoff.jsonl"))

    class _BrokenDB:
        async def execute(self, _stmt):
            raise RuntimeError("db down")

    assert asyncio.run(payoff.capture_terminal_payoff(_BrokenDB(), object(), "completed")) is None


def test_capture_terminal_payoff_tolerates_missing_timestamps(monkeypatch, tmp_path):
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "payoff.jsonl"))

    class _TaskNoTime:
        id = "task-2"
        execution_id = "exec-2"
        runtime_profile = "pro"
        dispatch_attempts = 0
        created_at = None
        updated_at = None

    db = _FakeDB([_FakeResult(rows=[("completed", 2)]), _FakeResult(one=(2, 300, 0.1))])
    record = asyncio.run(payoff.capture_terminal_payoff(db, _TaskNoTime(), "completed"))
    assert record is not None and record["latency"] == 0.0
    assert record["recovery"] == 0.0


def test_capture_terminal_payoff_is_silent_when_ledger_disabled(monkeypatch):
    monkeypatch.delenv("PAYOFF_LEDGER_PATH", raising=False)
    assert asyncio.run(payoff.capture_terminal_payoff(_FakeDB([]), object(), "completed")) is None
