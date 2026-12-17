"""外部判据审计三件套的用例：盲评包构造、一致率计算、自评结论泄漏审计。

要点不是"数字是多少"，而是**这三步都可复算、且失败会显式报错**：

1. 抽样必须真的脱敏并在两层去重（同一题不会既在通过层又在不通过层）；
2. 自评结论必须在进卡片前被逐行剔除，否则盲评不成立；
3. 评分表没填完要当场报错，宁可失败也不能把空值当 0 算进一致率；
4. κ 在退化分布（两边全同一个值）返回 0 而不是除零。
"""
from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
_MODULE_CACHE: dict[str, object] = {}


def import_script(name: str):
    if name in _MODULE_CACHE:
        return _MODULE_CACHE[name]
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _MODULE_CACHE[name] = module
    return module


def _record(task_id: str, arm: str, plan: str, accepted: bool) -> dict:
    return {
        "run_id": "run-x",
        "arm": arm,
        "task_id": task_id,
        "topic": f"题目-{task_id}",
        "plan": plan,
        "accepted": accepted,
        "review": '{"accepted": false, "blockers": ["缺日志字段"]}',
    }


def _write_root(root: Path) -> None:
    good = "阶段一：建表 t(id PK, v text)；验收：重复投递 10 次只落一条。accepted=true"
    plain = "阶段一：建表 t(id PK, v text)；验收：重复投递 10 次只落一条。"
    shard = root / "rep-1" / "shard-1"
    shard.mkdir(parents=True)
    (shard / "planning-a-task-1-extension.json").write_text(
        json.dumps(_record("task-1", "extension", good, True), ensure_ascii=False), encoding="utf-8"
    )
    (shard / "planning-a-task-2-baseline.json").write_text(
        json.dumps(_record("task-2", "baseline", plain, False), ensure_ascii=False), encoding="utf-8"
    )
    (shard / "planning-a-task-3-baseline.json").write_text(
        json.dumps(_record("task-3", "baseline", "  ", False), ensure_ascii=False), encoding="utf-8"
    )
    retry = shard / "_retry"
    retry.mkdir()
    (retry / "planning-a-task-9-baseline.json").write_text(
        json.dumps(_record("task-9", "baseline", plain, True), ensure_ascii=False), encoding="utf-8"
    )
    (shard / "broken.json").write_text("{not json", encoding="utf-8")
    (shard / "planning-a-nokey-baseline.json").write_text(json.dumps({"plan": "x"}), encoding="utf-8")


# ─── 盲评包构造 ─────────────────────────────────────────────────────


def test_sanitize_removes_self_verdict_only():
    mod = import_script("build_blind_audit_pack")
    text = "阶段一：建表\n\naccepted=true\n\n四个质量维度均具备，满足判定规则。\n\n验收：10 次只落一条。"
    cleaned = mod.sanitize(text)
    assert "accepted=true" not in cleaned
    assert "满足判定规则" not in cleaned
    assert "阶段一：建表" in cleaned
    assert "验收：10 次只落一条。" in cleaned
    assert mod.leak_count(text) == 2


def test_load_records_skips_bad_empty_and_retry(tmp_path):
    mod = import_script("build_blind_audit_pack")
    _write_root(tmp_path)
    rows = mod.load_records(tmp_path)
    assert {r["task_id"] for r in rows} == {"task-1", "task-2"}  # 空方案 / _retry / 坏文件被跳过
    assert all(r["plan"].strip() for r in rows)


def test_build_pack_end_to_end_strips_and_maps(tmp_path, monkeypatch):
    mod = import_script("build_blind_audit_pack")
    root = tmp_path / "root"
    _write_root(root)
    out = tmp_path / "pack"
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--root", str(root), "--out", str(out), "--n-accept", "1", "--n-reject", "1"],
    )
    assert mod.main() == 0
    cards = sorted((out / "cards").glob("card-*.md"))
    assert len(cards) == 2
    joined = "".join(p.read_text(encoding="utf-8") for p in cards)
    assert "accepted=true" not in joined  # 卡片已脱敏
    key = json.loads((out / "key" / "_key.json").read_text(encoding="utf-8"))
    assert len(key) == 2
    assert {v["judge_accepted"] for v in key.values()} == {True, False}
    assert len({v["task_id"] for v in key.values()}) == 2  # 两层不重叠
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert "leak_lines_removed" in index
    assert "评完再开" in (out / "README.md").read_text(encoding="utf-8")


def test_build_pack_on_empty_root_returns_2(tmp_path, monkeypatch):
    mod = import_script("build_blind_audit_pack")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(sys, "argv", ["x", "--root", str(empty), "--out", str(tmp_path / "o")])
    assert mod.main() == 2


# ─── 一致率计算 ────────────────────────────────────────────────────


def test_wilson_bounds_and_degenerate():
    mod = import_script("score_blind_audit")
    assert mod.wilson(0, 0) == (0.0, 0.0)
    lo, hi = mod.wilson(7, 15)
    assert 0.2 < lo < 0.25 and 0.68 < hi < 0.70
    lo, hi = mod.wilson(15, 15)
    assert lo > 0.7 and hi == 1.0


def test_kappa_perfect_negative_and_degenerate():
    mod = import_script("score_blind_audit")
    assert mod.cohen_kappa([True, False, True], [True, False, True]) == 1.0
    assert mod.cohen_kappa([], []) == 0.0
    assert mod.cohen_kappa([True, True], [True, True]) == 0.0  # 退化分布不除零
    assert mod.cohen_kappa([True, True, False, False], [False, False, True, True]) < 0


def _fill_form(pack: Path, marks: dict[str, tuple[str, str, str]]) -> None:
    header = ["C1", "C2", "C3"]
    lines = ["card_id,C1,C2,C3,verdict_note"]
    for card_id, trio in marks.items():
        lines.append(",".join([card_id, *trio, "证据"]))
    assert header  # 仅说明列序
    (pack / "form.csv").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def test_score_end_to_end(tmp_path, monkeypatch):
    build = import_script("build_blind_audit_pack")
    score = import_script("score_blind_audit")
    root = tmp_path / "root"
    _write_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--root", str(root), "--out", str(pack), "--n-accept", "1", "--n-reject", "1"],
    )
    assert build.main() == 0

    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    accepted_card = next(k for k, v in key.items() if v["judge_accepted"])
    rejected_card = next(k for k, v in key.items() if not v["judge_accepted"])
    _fill_form(pack, {accepted_card: ("1", "1", "1"), rejected_card: ("0", "1", "1")})

    monkeypatch.setattr(sys, "argv", ["x", "--pack", str(pack)])
    assert score.main() == 0
    payload = json.loads((pack / "agreement.json").read_text(encoding="utf-8"))
    assert payload["summary"]["n"] == 2
    assert payload["summary"]["external_pass"] == 1
    assert payload["summary"]["judge_pass"] == 1
    assert payload["summary"]["table"] == {"both_pass": 1, "judge_only": 0, "external_only": 0, "neither": 1}
    summary = score.summarize(score.load(pack))
    text = score.render(summary, score.load(pack))
    assert "一致率" in text and "C3" in text


def test_score_rejects_unfilled_form(tmp_path, monkeypatch):
    build = import_script("build_blind_audit_pack")
    score = import_script("score_blind_audit")
    root = tmp_path / "root"
    _write_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--root", str(root), "--out", str(pack), "--n-accept", "1", "--n-reject", "1"],
    )
    assert build.main() == 0
    with pytest.raises(SystemExit):
        score.load(pack)  # 空表的 C1 未填 → 直接失败，不把空值当否


def test_score_rejects_card_missing_from_key(tmp_path):
    score = import_script("score_blind_audit")
    pack = tmp_path / "pack"
    (pack / "key").mkdir(parents=True)
    (pack / "key" / "_key.json").write_text("{}", encoding="utf-8")
    (pack / "form.csv").write_text("card_id,C1,C2,C3,verdict_note\ncard-01,1,1,1,证据\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        score.load(pack)


# ─── 泄漏审计 ──────────────────────────────────────────────────────


def test_leakage_scan_and_summary(tmp_path):
    mod = import_script("audit_rubric_leakage")
    root = tmp_path / "results"
    _write_root(root)
    rows = mod.scan(root)
    assert len(rows) == 3  # 空方案仍入 records（形态为 empty=True），但不进比率分母
    summary = mod.summarize(rows)
    assert summary["n"] == 2
    assert summary["empty"] == 1
    arms = summary["by_arm"]
    assert arms["extension"]["self_verdict_rate"] == 1.0
    assert arms["baseline"]["self_verdict_rate"] == 0.0
    text = mod.render(summary)
    assert "自评结论占比" in text


def test_leakage_main_writes_outputs(tmp_path, monkeypatch):
    mod = import_script("audit_rubric_leakage")
    root = tmp_path / "results"
    _write_root(root)
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["x", "--root", str(root), "--out", str(out)])
    assert mod.main() == 0
    assert (out / "leakage.md").exists()
    payload = json.loads((out / "leakage.json").read_text(encoding="utf-8"))
    assert payload["summary"]["n"] == 2
    assert len(payload["records"]) == 3


def test_leakage_main_on_empty_root_returns_2(tmp_path, monkeypatch):
    mod = import_script("audit_rubric_leakage")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(sys, "argv", ["x", "--root", str(empty), "--out", str(tmp_path / "o")])
    assert mod.main() == 2


def test_form_csv_header_is_stable(tmp_path, monkeypatch):
    """表单列序是对外契约：人工回填与脚本读回都依赖它。"""
    build = import_script("build_blind_audit_pack")
    root = tmp_path / "root"
    _write_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(
        sys,
        "argv",
        ["x", "--root", str(root), "--out", str(pack), "--n-accept", "1", "--n-reject", "1"],
    )
    assert build.main() == 0
    with (pack / "form.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["card_id", "C1", "C2", "C3", "verdict_note"]


# ─── 可落地性全量复算 ────────────────────────────────────────────────

CONTRACT_PLAN = (
    "表 t_order(id uuid PRIMARY KEY, pre_key text, UNIQUE(pre_key))。"
    "POST /api/orders 返回 200 或 409。"
    "超时 300ms；最多重试 3 次，退避 1s, 2s, 4s。"
    "验收：重复投递 10 次只落一条。"
)


def _write_deliverable_root(root: Path) -> None:
    for arm, accepted in (("baseline", False), ("extension", True)):
        shard = root / "rep-1" / "shard-1"
        shard.mkdir(parents=True, exist_ok=True)
        rec = _record(f"task-{arm}", arm, CONTRACT_PLAN, accepted)
        (shard / f"planning-run-{arm}.json").write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8"
        )
    empty = root / "rep-1" / "shard-2"
    empty.mkdir(parents=True, exist_ok=True)
    (empty / "planning-run-empty.json").write_text(
        json.dumps({"arm": "baseline", "task_id": "t0", "plan": "  ", "accepted": False}),
        encoding="utf-8",
    )


def test_judge_contract_needs_fields_and_constraint():
    mod = import_script("audit_plan_deliverability")
    assert mod.judge_table("表 t_order(id uuid PRIMARY KEY, pre_key text)")
    assert mod.judge_table("`export_task`：`id, tenant_id, biz_type, pre_key`，唯一键 (tenant_id, pre_key)")
    assert not mod.judge_table("建一张订单表，字段自己定")
    assert mod.judge_api("POST /api/orders，返回 409 表示重复")
    assert not mod.judge_api("调用订单接口即可")


def test_retry_consistency_flags_contradiction():
    mod = import_script("audit_plan_deliverability")
    ok, note = mod.judge_retry_consistency("最多重试 3 次，退避 1s, 2s, 4s")
    assert ok and note == ""
    bad, note = mod.judge_retry_consistency("重试最多 1 次；首次 1s、第二次 2s、第三次 4s")
    assert not bad and "1" in note


def test_acceptance_requires_decidable_expectation():
    mod = import_script("audit_plan_deliverability")
    assert mod.judge_acceptance("验收：重复投递 10 次只落一条")
    assert not mod.judge_acceptance("验收：保证系统高可用、体验流畅")


def test_score_marks_all_three_criteria():
    mod = import_script("audit_plan_deliverability")
    good = mod.score(CONTRACT_PLAN)
    assert good["C1"] and good["C2"] and good["C3"] and good["pass"]
    no_accept = mod.score("表 t(id uuid PRIMARY KEY)；POST /api/x 返回 200；超时 300ms，最多重试 3 次")
    assert no_accept["C1"] and not no_accept["C3"] and not no_accept["pass"]


def test_load_cells_skips_empty_plans(tmp_path):
    mod = import_script("audit_plan_deliverability")
    root = tmp_path / "root"
    _write_deliverable_root(root)
    cells = mod.load_cells(root)
    assert len(cells) == 2
    assert {c["arm"] for c in cells} == {"baseline", "extension"}
    assert all(c["pass"] for c in cells)


def test_summarize_reports_both_calibers(tmp_path):
    mod = import_script("audit_plan_deliverability")
    root = tmp_path / "root"
    _write_deliverable_root(root)
    summary = mod.summarize(mod.load_cells(root))
    assert summary["total"] == 2
    assert summary["by_arm"]["baseline"]["judge_rate"] == 0.0
    assert summary["by_arm"]["extension"]["judge_rate"] == 1.0
    assert summary["by_arm"]["extension"]["deliverable_rate"] == 1.0
    assert "可落地口径通过" in mod.render(summary, None)


def test_validate_compares_with_manual_form(tmp_path):
    mod = import_script("audit_plan_deliverability")
    root = tmp_path / "root"
    _write_deliverable_root(root)
    cells = mod.load_cells(root)
    pack = tmp_path / "pack"
    (pack / "key").mkdir(parents=True)
    perfect = next(c for c in cells if c["arm"] == "extension")
    wrong = next(c for c in cells if c["arm"] == "baseline")
    (pack / "key" / "_key.json").write_text(
        json.dumps(
            {
                "card-01": {"source_file": perfect["file"], "arm": "extension"},
                "card-02": {"source_file": wrong["file"], "arm": "baseline"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pack / "form.csv").write_text(
        "card_id,C1,C2,C3,verdict_note\ncard-01,1,1,1,ok\ncard-02,0,1,1,与脚本不同\n",
        encoding="utf-8",
    )
    check = mod.validate(cells, pack)
    assert check["n"] == 2
    assert check["verdict_agree"] == 1
    assert check["criterion_agree"] == 5


def test_main_writes_outputs_and_fails_on_empty(tmp_path, monkeypatch):
    mod = import_script("audit_plan_deliverability")
    root = tmp_path / "root"
    _write_deliverable_root(root)
    out = tmp_path / "out" / "planning-v4"
    monkeypatch.setattr(sys, "argv", ["x", "--root", str(root), "--out", str(out)])
    assert mod.main() == 0
    assert (out.with_suffix(".md")).exists()
    payload = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["summary"]["total"] == 2

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(sys, "argv", ["x", "--root", str(empty), "--out", str(tmp_path / "o")])
    assert mod.main() == 2


# ─── 技能层对照盲评 ────────────────────────────────────────────────

SKILL_PLAN = (
    "表 t_order(id uuid PRIMARY KEY, pre_key text, UNIQUE(pre_key))。"
    "超时 300ms；最多重试 3 次，退避 1s, 2s, 4s。"
    "验收：重复投递 10 次只落一条。"
)


def _write_pair_root(root: Path) -> None:
    shard = root / "rep-1" / "shard-1"
    shard.mkdir(parents=True, exist_ok=True)
    for arm, plan in (
        ("baseline_rubric", "先设计订单表，再考虑失败处理。"),
        ("baseline_rubric_skill", SKILL_PLAN),
    ):
        rec = _record("task-1", arm, plan, accepted=True)
        (shard / f"planning-run-{arm}.json").write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8"
        )


def test_skill_ab_build_makes_paired_cards(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    out = tmp_path / "pack"
    monkeypatch.setattr(sys, "argv", ["x", "build", "--root", str(root), "--out", str(out), "--pairs", "1"])
    assert mod.main() == 0
    key = json.loads((out / "key" / "_key.json").read_text(encoding="utf-8"))
    assert len(key) == 2
    assert {v["arm"] for v in key.values()} == {"baseline_rubric", "baseline_rubric_skill"}
    with (out / "form.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["card_id", "C1", "C2", "C3", "verdict_note"]
    assert len(rows) == 3


def test_skill_ab_build_requires_enough_pairs(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    monkeypatch.setattr(
        sys, "argv", ["x", "build", "--root", str(root), "--out", str(tmp_path / "p"), "--pairs", "5"]
    )
    assert mod.main() == 2


def test_skill_ab_score_groups_and_agreement(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(sys, "argv", ["x", "build", "--root", str(root), "--out", str(pack), "--pairs", "1"])
    assert mod.main() == 0
    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    rows = ["card_id,C1,C2,C3,verdict_note"]
    for cid, meta in key.items():
        marks = "1,1,1" if meta["arm"].endswith("_skill") else "0,1,1"
        rows.append(f"{cid},{marks},note")
    (pack / "form.csv").write_text("\n".join(rows) + "\n", encoding="utf-8-sig")
    monkeypatch.setattr(sys, "argv", ["x", "score", "--pack", str(pack)])
    assert mod.main() == 0
    payload = json.loads((pack / "agreement.json").read_text(encoding="utf-8"))
    assert payload["groups"]["skill"]["manual_pass"] == 1
    assert payload["groups"]["noskill"]["manual_pass"] == 0
    assert payload["paired"]["skill_better"] == 1
    assert payload["paired"]["skill_worse"] == 0


def test_skill_ab_score_rejects_incomplete_form(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(sys, "argv", ["x", "build", "--root", str(root), "--out", str(pack), "--pairs", "1"])
    assert mod.main() == 0
    monkeypatch.setattr(sys, "argv", ["x", "score", "--pack", str(pack)])
    assert mod.main() == 2  # 空表单：宁可失败也不把空值当否


def test_wilson_bounds():
    mod = import_script("skill_ab_pack")
    lo, hi = mod.wilson(0, 0)
    assert (lo, hi) == (0.0, 0.0)
    lo, hi = mod.wilson(5, 5)
    assert lo > 0.5 and hi == 1.0


def test_skill_ab_second_rater_kappa(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(sys, "argv", ["x", "build", "--root", str(root), "--out", str(pack), "--pairs", "1"])
    assert mod.main() == 0
    assert (pack / "form-rater2.csv").exists()
    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    cids = sorted(key)
    (pack / "form.csv").write_text(
        "card_id,C1,C2,C3,verdict_note\n" + "\n".join(f"{c},1,0,1,n" for c in cids) + "\n", encoding="utf-8-sig"
    )
    (pack / "form-rater2.csv").write_text(
        "card_id,C1,C2,C3,verdict_note\n"
        + "\n".join(f"{c},1,0,1,n" if i == 0 else f"{c},0,0,1,n" for i, c in enumerate(cids))
        + "\n",
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(sys, "argv", ["x", "score", "--pack", str(pack), "--form2", "form-rater2.csv"])
    assert mod.main() == 0
    payload = json.loads((pack / "agreement.json").read_text(encoding="utf-8"))
    second = payload["second_rater"]
    assert second["criterion_agreement"]["total"] == 3 * len(cids)
    assert second["criterion_agreement"]["hits"] == 3 * len(cids) - 1
    assert second["kappa_criterion"] is not None


def test_skill_ab_score_missing_second_form(tmp_path, monkeypatch):
    mod = import_script("skill_ab_pack")
    root = tmp_path / "root"
    _write_pair_root(root)
    pack = tmp_path / "pack"
    monkeypatch.setattr(sys, "argv", ["x", "build", "--root", str(root), "--out", str(pack), "--pairs", "1"])
    assert mod.main() == 0
    monkeypatch.setattr(sys, "argv", ["x", "score", "--pack", str(pack), "--form2", "nope.csv"])
    assert mod.main() == 2
