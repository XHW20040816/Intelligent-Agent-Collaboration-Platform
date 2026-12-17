"""跨厂商配对分析与判定器一致性抽检两组脚本的用例。

要点不在"数字是多少"，而在：区间/检验在退化输入（0 题、全一致、有 error 的格）
下必须给出确定结果而不是抛异常；两条"重判"路径的判定都走同一个通过定义
（判定器接受 ∧ 结构门通过），避免脚本之间口径漂移。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
_MODULE_CACHE: dict[str, object] = {}


def import_script(name: str):
    if name in _MODULE_CACHE:
        return _MODULE_CACHE[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _MODULE_CACHE[name] = module
    return module


def _record(task_id: str, arm: str, *, accepted: bool, structure: bool, error: str | None = None) -> dict:
    rec = {
        "task_id": task_id,
        "arm": arm,
        "topic": f"题目-{task_id}",
        "plan": "方案正文",
        "accepted": accepted,
        "structure": {"passed": structure},
        "usage": {"model_calls": 4, "prompt_chars": 100, "completion_chars": 50},
        "duration_seconds": 12.5,
    }
    if error:
        rec["error"] = error
    return rec


def _write(root: Path, dirname: str, recs: list[dict], arm: str) -> Path:
    run_dir = root / dirname / "planning" / "rep-1"
    run_dir.mkdir(parents=True, exist_ok=True)
    for rec in recs:
        (run_dir / f"planning-{rec['task_id']}-{arm}.json").write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8"
        )
    return run_dir


# ─── analyze_crossvendor：统计原语 ───────────────────────────────────────────


def test_wilson_degenerate_inputs() -> None:
    mod = import_script("analyze_crossvendor")
    assert mod.wilson(0, 0) == (0.0, 0.0)
    lo, hi = mod.wilson(15, 15)
    assert 0.0 <= lo < 1.0 and hi == 1.0
    lo2, hi2 = mod.wilson(0, 15)
    assert lo2 == 0.0 and 0.0 < hi2 < 1.0


def test_mcnemar_exact_is_symmetric_and_capped() -> None:
    mod = import_script("analyze_crossvendor")
    assert mod.mcnemar_exact(0, 0) == 1.0
    assert mod.mcnemar_exact(1, 0) == pytest.approx(1.0)
    assert mod.mcnemar_exact(2, 1) == pytest.approx(mod.mcnemar_exact(1, 2))
    assert mod.mcnemar_exact(5, 5) <= 1.0


def test_passed_requires_verdict_and_structure() -> None:
    mod = import_script("analyze_crossvendor")
    assert mod.passed(_record("t1", "a", accepted=True, structure=True)) is True
    assert mod.passed(_record("t1", "a", accepted=True, structure=False)) is False
    assert mod.passed(_record("t1", "a", accepted=False, structure=True)) is False
    assert mod.passed(_record("t1", "a", accepted=True, structure=True, error="timeout")) is False


def test_load_skips_bad_json_and_missing_dir(tmp_path: Path) -> None:
    mod = import_script("analyze_crossvendor")
    assert mod.load(tmp_path / "nope") == {}
    run_dir = _write(tmp_path, "arm-a", [_record("t1", "a", accepted=True, structure=True)], "arm")
    (run_dir / "planning-broken-arm.json").write_text("{not json", encoding="utf-8")
    loaded = mod.load(tmp_path / "arm-a", "arm")
    assert list(loaded) == ["t1"]


def test_usage_of_sums_and_tolerates_missing_fields() -> None:
    mod = import_script("analyze_crossvendor")
    recs = [_record("t1", "a", accepted=True, structure=True), {"task_id": "t2", "duration_seconds": None}]
    usage = mod.usage_of(recs)
    assert usage["cells"] == 2
    assert usage["calls"] == 4
    assert usage["prompt_chars"] == 100
    assert usage["duration_sum"] == pytest.approx(12.5)


def test_compare_returns_none_without_overlap() -> None:
    mod = import_script("analyze_crossvendor")
    arm = {"t1": _record("t1", "a", accepted=True, structure=True)}
    base = {"t2": _record("t2", "b", accepted=True, structure=True)}
    assert mod.compare(arm, base, ["t1"]) is None


def test_compare_counts_discordant_pairs() -> None:
    mod = import_script("analyze_crossvendor")
    arm = {t: _record(t, "a", accepted=True, structure=True) for t in ("t1", "t2", "t3")}
    base = {
        "t1": _record("t1", "b", accepted=True, structure=True),
        "t2": _record("t2", "b", accepted=False, structure=True),
        "t3": _record("t3", "b", accepted=True, structure=True),
    }
    stats = mod.compare(arm, base, ["t1", "t2", "t3"])
    assert stats is not None
    assert stats["overlap"] == 3
    assert stats["arm_pass"] == 3 and stats["base_pass"] == 2
    assert stats["only_arm"] == 1 and stats["only_base"] == 0
    assert stats["agreement"] == pytest.approx(2 / 3)
    assert stats["delta"] == pytest.approx(1 / 3)


def test_main_writes_summary_and_reports_missing_arm(tmp_path: Path, capsys) -> None:
    mod = import_script("analyze_crossvendor")
    assert mod.main(["--results-dir", str(tmp_path)]) == 1
    assert "找不到跨厂商臂记录" in capsys.readouterr().out

    arm = "extension_mixed_skill"
    _write(tmp_path, "cross", [_record(f"t{i}", arm, accepted=True, structure=True) for i in (1, 2, 3)], arm)
    _write(
        tmp_path,
        "same",
        [
            _record("t1", arm, accepted=True, structure=True),
            _record("t2", arm, accepted=False, structure=True),
            _record("t3", arm, accepted=True, structure=True),
        ],
        arm,
    )
    out = tmp_path / "out" / "summary.json"
    code = mod.main(
        [
            "--results-dir",
            str(tmp_path),
            "--cross",
            "cross",
            "--same",
            "same",
            "--flash",
            "absent",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["cross"]["pass"] == 3
    assert summary["baselines"]["same"]["base_pass"] == 2
    assert "同厂跨档(flash 基座): 无同题记录" in capsys.readouterr().out


# ─── judge_consistency_check：重判与一致率 ──────────────────────────────────


def test_accepted_and_load(tmp_path: Path) -> None:
    mod = import_script("judge_consistency_check")
    assert mod.accepted(_record("t", "a", accepted=True, structure=True)) is True
    assert mod.accepted(_record("t", "a", accepted=True, structure=False)) is False
    assert mod.load(tmp_path / "missing") == {}
    _write(tmp_path, "old", [_record("t1", "arm", accepted=True, structure=True)], "arm")
    assert list(mod.load(tmp_path / "old", "arm")) == ["t1"]


def test_rescan_uses_injected_judge() -> None:
    mod = import_script("judge_consistency_check")
    records = {
        "t1": _record("t1", "a", accepted=True, structure=True),
        "t2": _record("t2", "a", accepted=False, structure=False),
    }

    async def fake_judge(rec: dict) -> bool:
        return rec["task_id"] == "t2"

    rows = asyncio.run(mod.rescan(["t1", "t2"], records, fake_judge))
    assert rows == [
        {"task": "t1", "old": True, "new": False},
        {"task": "t2", "old": False, "new": True},
    ]


def test_summarize_agreement_and_empty_input() -> None:
    mod = import_script("judge_consistency_check")
    empty = mod.summarize([], "new", "old", "arm")
    assert empty["agreement"] == 0.0 and empty["old_pass"] == 0 and empty["new_pass"] == 0

    rows = [
        {"task": "t1", "old": True, "new": True},
        {"task": "t2", "old": False, "new": True},
        {"task": "t3", "old": True, "new": True},
    ]
    stats = mod.summarize(rows, "new", "old", "arm")
    assert stats["agreement"] == pytest.approx(0.667, abs=1e-3)
    assert stats["old_pass"] == 2 and stats["new_pass"] == 3


def test_main_without_records_returns_error(tmp_path: Path, capsys, monkeypatch) -> None:
    mod = import_script("judge_consistency_check")
    monkeypatch.setattr(mod, "_make_judge", lambda *a, **k: pytest.fail("不应构造判定器"))
    code = asyncio.run(mod.main(["--results-dir", str(tmp_path)]))
    assert code == 1
    assert "缺记录" in capsys.readouterr().out
