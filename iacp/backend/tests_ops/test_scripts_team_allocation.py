"""任务分配离线对照基准：语义开关（`--semantic on|off|both`）的正确性。

要点不是"差值是多少"，而是**差值可不可归因**：

1. 两轮必须用同一批场景（同一 seed、同一随机噪声），否则 on−off 的差值里
   混进了场景差异；
2. `--semantic on` 必须与历史结果完全一致（默认口径不能被新开关改掉）；
3. 语义关掉时，两侧都走生产缺省分 0.3，而不是随意换一个常数；
4. 自诊断要能识别"语义分不过是类型匹配的加噪版本"，避免把噪声稀释当成语义价值。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

# 这个脚本不属 backend/scripts（那是独立包），它在仓库 iacp/scripts 下，
# 因此按文件路径装载，不能走 `scripts.xxx` 的包导入。
SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
_MODULE_CACHE: dict[str, object] = {}
MODULE = "team_allocation_benchmark"


def import_script(name: str):
    if name in _MODULE_CACHE:
        return _MODULE_CACHE[name]
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _MODULE_CACHE[name] = module
    return module

SEED = 20261209


def test_same_seed_is_deterministic():
    mod = import_script(MODULE)
    first, _ = mod._run_pass(SEED, 3, semantic=True)
    second, _ = mod._run_pass(SEED, 3, semantic=True)
    assert [r["scenario_id"] for r in first] == [r["scenario_id"] for r in second]
    for a, b in zip(first, second, strict=False):
        assert a["central"]["expected_quality"] == b["central"]["expected_quality"]
        assert a["ioa"]["assignments"] == b["ioa"]["assignments"]


def test_on_off_passes_share_scenarios_and_noise():
    """on/off 两轮的同号场景必须一一对应：节点数、Agent 数、中央臂分工都可比。"""
    mod = import_script(MODULE)
    on_rows, _ = mod._run_pass(SEED, 3, semantic=True)
    off_rows, _ = mod._run_pass(SEED, 3, semantic=False)
    assert [r["scenario_id"] for r in on_rows] == [r["scenario_id"] for r in off_rows]
    for on, off in zip(on_rows, off_rows, strict=False):
        assert on["nodes"] == off["nodes"]
        assert on["agents"] == off["agents"]
        # 语义只影响"选谁"，不该改变覆盖率：覆盖率是节点是否被指派
        assert on["central"]["coverage"] == off["central"]["coverage"]


def test_semantic_off_uses_production_default_score():
    mod = import_script(MODULE)
    scenario = {
        "semantic": {"n0": {"a0": 0.91}},
        "agents": [],
        "nodes": [],
    }
    assert mod._semantic_value(scenario, "n0", "a0", semantic=True) == 0.91
    assert mod._semantic_value(scenario, "n0", "a0", semantic=False) == mod.SEMANTIC_NEUTRAL
    # 缺项也要落到中性分，不能 KeyError
    assert mod._semantic_value(scenario, "n9", "a9", semantic=True) == mod.SEMANTIC_NEUTRAL


def test_central_awards_differ_between_on_and_off():
    """语义开/关必须真的改变授标结果，否则开关是空转。"""
    mod = import_script(MODULE)
    on_rows, _ = mod._run_pass(SEED, 3, semantic=True)
    off_rows, _ = mod._run_pass(SEED, 3, semantic=False)
    changed = [
        (on, off)
        for on, off in zip(on_rows, off_rows, strict=False)
        if on["central"]["assignments"] != off["central"]["assignments"]
    ]
    assert changed, "语义开关没有改变任何场景的分工，说明它没有真正接入打分"


def test_type_agreement_diagnostic_in_range():
    mod = import_script(MODULE)
    rng = mod.random.Random(SEED)
    for family in mod.FAMILIES:
        scenario = mod._make_scenario(rng, family, 1)
        value = mod._type_agreement(scenario)
        assert 0.0 <= value <= 1.0


def test_cli_semantic_both_emits_ablation(monkeypatch, capsys):
    mod = import_script(MODULE)
    monkeypatch.setattr("sys.argv", ["team_allocation_benchmark", "--per-family", "2",
                                     "--semantic", "both"])
    assert mod.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["semantic_mode"] == "both"
    assert "summary_no_semantic" in payload
    ablation = payload["semantic_ablation"]
    assert ablation["paired_scenarios"] == payload["scenario_count"]
    assert ablation["on_minus_off"]["central"]["expected_quality"]["ci95"]
    assert ablation["interpretation"]
    assert "rows" not in payload  # rows 不打印，避免刷屏


def test_cli_semantic_on_keeps_legacy_shape(monkeypatch, capsys):
    mod = import_script(MODULE)
    monkeypatch.setattr("sys.argv", ["team_allocation_benchmark", "--per-family", "2",
                                     "--semantic", "on"])
    assert mod.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["semantic_mode"] == "on"
    # 默认口径不新增 summary_no_semantic，旧的消费方（文档/图表）继续可用
    assert "summary_no_semantic" not in payload
    assert "semantic_ablation" not in payload


def test_cli_semantic_off_only(monkeypatch, capsys):
    mod = import_script(MODULE)
    monkeypatch.setattr("sys.argv", ["team_allocation_benchmark", "--per-family", "2",
                                     "--semantic", "off"])
    assert mod.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["semantic_mode"] == "off"
    assert payload["scenario_count"] == 8  # 4 个场景族 × 2
    assert payload["summary"]["all"]["central"]


def test_load_measured_rates_filters_unknown_types(tmp_path):
    mod = import_script(MODULE)
    path = tmp_path / "rates.json"
    path.write_text(
        json.dumps(
            {
                "by_type": {"code": 0.91, "test": "0.8", "review": 1.4, "nope": 0.5},
                "source": "unit-test",
                "sample": 120,
            }
        ),
        encoding="utf-8",
    )
    meta = mod.load_measured_rates(str(path))
    # 未知类型丢弃、越界裁剪到 [0,1]、字符串数字可解析
    assert meta["by_type"] == {"code": 0.91, "test": 0.8, "review": 1.0}
    assert meta["source"] == "unit-test"
    assert meta["sample"] == 120


def test_measured_rates_replace_simulated_success_rates(tmp_path, monkeypatch, capsys):
    mod = import_script(MODULE)
    path = tmp_path / "rates.json"
    path.write_text(json.dumps({"by_type": {"code": 0.95, "test": 0.9}}), encoding="utf-8")
    out = tmp_path / "out.json"
    monkeypatch.setattr(
        "sys.argv",
        ["team_allocation_benchmark", "--per-family", "1", "--semantic", "on",
         "--rates-from", str(path), "--out", str(out)],
    )
    assert mod.main() == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["rates_source"]["mode"] == "measured"
    assert payload["rates_source"]["by_type"]["code"] == 0.95
    # 没给的类型退回仿真值，且结果里明说"只有一半是实测"
    assert "匹配度仍是规则定义" in payload["rates_source"]["note"]
    capsys.readouterr()
