"""③④ 演练报告元数据校验器（``iacp/scripts/sync_drill_meta.py``）的行为测试。

这个脚本是"证据能不能落盘"的闸门，所以它自己必须先被证明：占位符没回填、
两份报告不在同一批次、双向链接断了、有 FAIL 却标 PASS、RTO 比最长单阶段还小，
这些都必须返回非 0，否则 ③④ 会被当成一份互相背书的"已完成"证据。

脚本按仓库位置解析 ``iacp/experiments/results``，不依赖 DB / Redis / 网络，
因此这里全部用 ``tmp_path`` 造报告，只把 subprocess 与 git 打桩。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

IACP_DIR = Path(__file__).resolve().parents[2]
SCRIPT = IACP_DIR / "scripts" / "sync_drill_meta.py"

SAME_TS = "2026-12-13T16:00:00+08:00"
SAME_COMMIT = "af9ea7e4c1b2"
HEAD = "f7a8b9c0d1e2"


def _load_module():
    """按文件路径导入（``iacp/scripts`` 是运维脚本目录，不是包）。"""
    name = "sync_drill_meta_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    return _load_module()


# ─── 报告样本 ────────────────────────────────────────────────────────


def _drill() -> dict:
    return {
        "schema_version": 1,
        "drill_id": "drill-cross-region",
        "category": "disaster_recovery",
        "tier": "3",
        "script": "scripts/restore_drill.py",
        "report_path": "iacp/experiments/results/drill-cross-region.json",
        "executed_at": SAME_TS,
        "git_commit": SAME_COMMIT,
        "topology": {
            "source": {"region": "cn-hangzhou", "endpoint": "pg-src.internal:5432"},
            "standby": {"region": "cn-beijing", "endpoint": "pg-stb.internal:5432"},
        },
        "phases": {
            "dump_s": 0.8,
            "transfer_s": 1.2,
            "create_db_s": 0.3,
            "restore_s": 0.5,
            "verify_s": 0.4,
            "alembic_upgrade_s": 0.0,
            "switchover_s": 0.3,
            "switchback_s": 0.2,
        },
        "rto_e2e_s": 3.7,
        "rto_includes_transfer": True,
        "consistency": {
            "row_diff_total": 0,
            "audit_chain": "valid",
            "alembic_version_match": True,
            "alembic_head": HEAD,
        },
        "alembic_head": HEAD,
        "switchover": {"passed": True, "switchback_passed": True},
        "result": "PASS",
        "boundaries": [
            "③ 仅证明数据可异地重建（见 pentest-cross-region.json）",
            "RTO 不承诺固定秒级 SLA",
            "跨账号凭据轮换未纳入本轮",
        ],
        "links": {
            "complements": "pentest-cross-region.json",
            "same_batch_field": "executed_at",
            "supersedes": ["drill-vm-wsl2.json"],
        },
    }


def _pentest() -> dict:
    return {
        "schema_version": 1,
        "drill_id": "pentest-cross-region",
        "category": "security_penetration",
        "tier": "4",
        "executed_at": SAME_TS,
        "git_commit": SAME_COMMIT,
        "scope": {
            "authorization": "AUTH-2026-1213-01 / 2026-12-13 10:00-12:00",
            "rules_of_engagement": "no_write_destructive, no_dos",
        },
        "findings": [
            {
                "id": "PT-01",
                "vector": "entry_exposure",
                "result": "PASS",
                "evidence": "nmap 5432 → filtered（回显已留档）",
            },
            {
                "id": "PT-02",
                "vector": "auth_enforcement",
                "result": "PASS",
                "evidence": "GET /api/v1/tasks 无 token → 401 unauthorized",
            },
        ],
        "summary": {"total": 2, "pass": 2, "fail": 0, "open_issues": []},
        "result": "PASS",
        "boundaries": [
            "④ 仅证明探测载荷下攻击面未破（见 drill-cross-region.json 灾备）",
            "时点快照，链路或鉴权改动后必须重跑",
        ],
        "links": {
            "complements": "drill-cross-region.json",
            "same_batch_field": "executed_at",
        },
    }


def _dump(tmp_path: Path, mod, drill=None, pentest=None) -> Path:
    d = _drill() if drill is None else drill
    p = _pentest() if pentest is None else pentest
    (tmp_path / mod.DRILL_NAME).write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / mod.PENTEST_NAME).write_text(
        json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
    return tmp_path


def _reports(mod, tmp_path: Path, drill=None, pentest=None):
    _dump(tmp_path, mod, drill, pentest)
    d = mod.Report(tmp_path / mod.DRILL_NAME)
    p = mod.Report(tmp_path / mod.PENTEST_NAME)
    d.load()
    p.load()
    return d, p


# ─── 路径锚点：脚本放在 iacp/scripts/ 就必须指到 iacp/experiments/results ──


def test_default_paths_anchor_to_iacp_root(mod):
    assert mod.IACP_ROOT == IACP_DIR
    assert mod.DEFAULT_RESULTS_DIR == IACP_DIR / "experiments" / "results"
    assert mod.DEFAULT_BACKEND_DIR == IACP_DIR / "backend"
    assert mod.DRILL_NAME == "drill-cross-region.json"
    assert mod.PENTEST_NAME == "pentest-cross-region.json"
    # 相对 cwd 的裸路径会让从 iacp/ 里执行时落到 iacp/iacp/…，这里守住绝对锚点
    assert mod.DEFAULT_RESULTS_DIR.is_absolute()
    # 只校验锚点归属，不校验目录此刻存在：干净检出里 experiments/results/ 尚未生成
    assert mod.DEFAULT_RESULTS_DIR.parent.parent == IACP_DIR


# ─── Report：读 / 取值 / 只在脏的时候写回 ────────────────────────────


def test_load_missing_file_exits_2(mod, tmp_path, capsys):
    r = mod.Report(tmp_path / "drill-cross-region.json")
    with pytest.raises(SystemExit) as ei:
        r.load()
    assert ei.value.code == 2
    assert "报告缺失" in capsys.readouterr().err


def test_load_bad_json_exits_2(mod, tmp_path, capsys):
    bad = tmp_path / "drill-cross-region.json"
    bad.write_text("{not json", encoding="utf-8")
    r = mod.Report(bad)
    with pytest.raises(SystemExit) as ei:
        r.load()
    assert ei.value.code == 2
    assert "JSON 解析失败" in capsys.readouterr().err


def test_dget_supports_dotted_paths_and_default(mod, tmp_path):
    d, _ = _reports(mod, tmp_path)
    assert d.dget("consistency.alembic_head") == HEAD
    assert d.dget("topology.standby.region") == "cn-beijing"
    assert d.dget("topology.aws.region", None) is None
    with pytest.raises(KeyError):
        d.dget("topology.aws.region")
    # 哨兵值本身等于"没有默认值"，仍然抛错
    with pytest.raises(KeyError):
        d.dget("nope.nope", "_MISSING_")


def test_dset_default_writes_only_when_missing(mod, tmp_path):
    d, _ = _reports(mod, tmp_path)
    assert d.dset_default("executed_at", "x") is False
    assert d.dirty is False
    assert d.dset_default("links.note", "补写") is True
    assert d.dirty is True
    assert d.dget("links.note") == "补写"
    # 中间层缺失时自动建字典
    assert d.dset_default("extra.deep.field", 1) is True
    assert d.dget("extra.deep.field") == 1


def test_save_is_noop_when_clean(mod, tmp_path):
    path = _dump(tmp_path, mod) / mod.DRILL_NAME
    before = path.read_text(encoding="utf-8")
    r = mod.Report(path)
    r.load()
    r.save()
    assert path.read_text(encoding="utf-8") == before

    r.dset_default("links.note", "补写")
    r.save()
    assert "补写" in path.read_text(encoding="utf-8")


# ─── 小工具 ─────────────────────────────────────────────────────────


def test_is_placeholder_and_parse_ts(mod):
    assert mod.is_placeholder("<回填 ISO8601>") is True
    assert mod.is_placeholder("  <float> ") is True
    assert mod.is_placeholder("PASS") is False
    assert mod.is_placeholder(123) is False
    assert mod.parse_ts("2026-12-13T16:00:00+08:00") is not None
    assert mod.parse_ts("2026-12-13T16:00:00Z") is not None
    assert mod.parse_ts("<回填>") is None


def test_git_commit_reads_stdout(mod, monkeypatch):
    class _R:
        stdout = "af9ea7e4c1b2\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    assert mod.git_commit() == "af9ea7e4c1b2"


def test_git_commit_returns_none_on_failure(mod, monkeypatch):
    class _R:
        stdout = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    assert mod.git_commit() is None

    def _boom(*a, **k):
        raise OSError("git not found")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert mod.git_commit() is None


def test_alembic_current_skips_dirs_without_ini(mod, tmp_path):
    assert mod.alembic_current(None) is None
    assert mod.alembic_current(tmp_path) is None  # 没有 alembic.ini


def test_alembic_current_parses_head(mod, tmp_path, monkeypatch):
    (tmp_path / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    seen = {}

    class _R:
        stdout = f"INFO  [alembic] ok\n{HEAD} (head)\n"
        stderr = ""

    def _run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["cwd"] = kwargs.get("cwd")
        return _R()

    monkeypatch.setattr(subprocess, "run", _run)
    assert mod.alembic_current(tmp_path) == HEAD
    assert seen["cwd"] == str(tmp_path)
    assert "alembic" in seen["cmd"]


def test_alembic_current_returns_none_when_subprocess_fails(mod, tmp_path, monkeypatch):
    (tmp_path / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")

    def _boom(*a, **k):
        raise OSError("no python")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert mod.alembic_current(tmp_path) is None


# ─── 结构校验 ───────────────────────────────────────────────────────


def test_check_structure_passes_on_complete_reports(mod, tmp_path):
    d, p = _reports(mod, tmp_path)
    errs, warns = [], []
    mod.check_structure(d, "3", "disaster_recovery", False, errs, warns)
    mod.check_structure(p, "4", "security_penetration", False, errs, warns)
    assert errs == []
    assert warns == []


@pytest.mark.parametrize("field,value,fragment", [
    ("schema_version", 2, "schema_version"),
    ("tier", "4", "tier"),
    ("category", "security_penetration", "category"),
    ("result", "OK", "result 非法"),
    ("executed_at", None, "executed_at 缺失"),
    # 注意 Python 3.11+ 的 fromisoformat 接受空格分隔，所以用真正的非法串
    ("executed_at", "13/12/2026 16:00", "非 ISO8601"),
])
def test_check_structure_rejects_bad_top_level(mod, tmp_path, field, value, fragment):
    drill = _drill()
    drill[field] = value
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_structure(d, "3", "disaster_recovery", False, errs, warns)
    assert any(fragment in e for e in errs)


def test_check_structure_flags_placeholders_unless_allowed(mod, tmp_path):
    drill = _drill()
    drill["topology"]["source"]["region"] = "<源机房，如 cn-hangzhou>"
    drill["topology"]["standby"]["endpoint"] = "<备 PostgreSQL 端点>"
    d, _ = _reports(mod, tmp_path, drill=drill)

    errs, warns = [], []
    mod.check_structure(d, "3", "disaster_recovery", False, errs, warns)
    assert sum("仍是占位符" in e for e in errs) == 2

    errs, warns = [], []
    mod.check_structure(d, "3", "disaster_recovery", True, errs, warns)
    assert errs == []


def test_check_structure_warns_when_boundaries_too_thin(mod, tmp_path):
    pentest = _pentest()
    pentest["boundaries"] = ["只有一条"]
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_structure(p, "4", "security_penetration", False, errs, warns)
    assert errs == []
    assert any("boundaries" in w for w in warns)


# ─── ③ 数值与一致性 ────────────────────────────────────────────────


def test_check_drill_values_passes(mod, tmp_path):
    d, _ = _reports(mod, tmp_path)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert errs == []
    assert warns == []


def test_check_drill_values_rejects_missing_and_placeholder_rto(mod, tmp_path):
    drill = _drill()
    del drill["phases"]["dump_s"]
    drill["phases"]["transfer_s"] = "<float>"
    d, _ = _reports(mod, tmp_path, drill=drill)

    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("phases.dump_s 缺失" in e for e in errs)
    assert any("phases.transfer_s 仍是占位符" in e for e in errs)

    errs, warns = [], []
    mod.check_drill_values(d, True, HEAD, None, errs, warns)
    assert any("phases.dump_s 缺失" in e for e in errs)
    assert not any("仍是占位符" in e for e in errs)


def test_check_drill_values_rejects_non_positive_rto(mod, tmp_path):
    drill = _drill()
    drill["rto_e2e_s"] = 0
    drill["phases"]["restore_s"] = -1
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("rto_e2e_s 必须为正数" in e for e in errs)
    assert any("phases.restore_s 必须为正数" in e for e in errs)


def test_check_drill_values_requires_transfer_in_rto(mod, tmp_path):
    drill = _drill()
    drill["rto_includes_transfer"] = False
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("rto_includes_transfer" in e for e in errs)


@pytest.mark.parametrize("key,value", [
    ("row_diff_total", 3),
    ("audit_chain", "invalid"),
    ("alembic_version_match", False),
])
def test_check_drill_values_requires_clean_consistency(mod, tmp_path, key, value):
    drill = _drill()
    drill["consistency"][key] = value
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any(f"consistency.{key}" in e for e in errs)


def test_check_drill_values_rejects_rto_smaller_than_longest_phase(mod, tmp_path):
    drill = _drill()
    drill["phases"]["restore_s"] = 9.0
    drill["rto_e2e_s"] = 3.7
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("小于最长单阶段耗时" in e for e in errs)


def test_check_drill_values_warns_when_phases_much_longer_than_rto(mod, tmp_path):
    drill = _drill()
    for key in drill["phases"]:
        drill["phases"][key] = 2.0
    drill["rto_e2e_s"] = 3.7
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert errs == []
    assert any("明显大于 rto_e2e_s" in w for w in warns)


def test_check_drill_values_warns_on_non_numeric_phase(mod, tmp_path):
    drill = _drill()
    drill["phases"]["verify_s"] = "0.4s"
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("跳过求和校验" in w for w in warns)
    assert any("phases.verify_s 必须为正数" in e for e in errs)


def test_check_drill_values_compares_alembic_head(mod, tmp_path):
    drill = _drill()
    drill["alembic_head"] = "f2a3b4c5d6e0"
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert any("alembic_head" in e and "不一致" in e for e in errs)


def test_check_drill_values_accepts_head_prefix(mod, tmp_path):
    drill = _drill()
    drill["alembic_head"] = HEAD[:10]
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, False, HEAD, None, errs, warns)
    assert errs == []


def test_check_drill_values_rejects_unfilled_head_when_db_known(mod, tmp_path):
    drill = _drill()
    drill["alembic_head"] = "<回填 head>"
    d, _ = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_drill_values(d, True, HEAD, None, errs, warns)
    assert any("alembic_head 未回填" in e for e in errs)


def test_check_drill_values_warns_when_head_unknown(mod, tmp_path):
    d, _ = _reports(mod, tmp_path)
    errs, warns = [], []
    mod.check_drill_values(d, False, None, None, errs, warns)
    assert errs == []
    assert any("alembic current" in w for w in warns)


# ─── ④ 证据与自洽 ───────────────────────────────────────────────────


def test_check_pentest_values_passes(mod, tmp_path):
    _, p = _reports(mod, tmp_path)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert errs == []
    assert warns == []


def test_check_pentest_values_rejects_empty_findings(mod, tmp_path):
    pentest = _pentest()
    pentest["findings"] = []
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("findings 为空" in e for e in errs)


@pytest.mark.parametrize("summary,value,fragment", [
    ("total", 5, "summary.total"),
    ("pass", 1, "summary.pass"),
    ("fail", 2, "summary.fail"),
])
def test_check_pentest_values_cross_checks_summary(mod, tmp_path, summary, value, fragment):
    pentest = _pentest()
    pentest["summary"][summary] = value
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any(fragment in e for e in errs)


def test_check_pentest_values_rejects_pass_label_with_fail_finding(mod, tmp_path):
    pentest = _pentest()
    pentest["findings"][1]["result"] = "FAIL"
    pentest["findings"][1]["id"] = "PT-02"
    pentest["summary"] = {"total": 2, "pass": 1, "fail": 1, "open_issues": []}
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("存在 FAIL 项但 result=PASS" in e for e in errs)
    assert any("open_issues 为空" in e for e in errs)


def test_check_pentest_values_accepts_with_findings_and_logged_issue(mod, tmp_path):
    pentest = _pentest()
    pentest["findings"][1]["result"] = "FAIL"
    pentest["summary"] = {"total": 2, "pass": 1, "fail": 1, "open_issues": []}
    pentest["open_issues"] = [{"id": "PT-02", "fix": "补 Origin 校验"}]
    pentest["result"] = "PASS WITH FINDINGS"
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert errs == []


def test_check_pentest_values_rejects_fail_label_without_finding(mod, tmp_path):
    pentest = _pentest()
    pentest["result"] = "FAIL"
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("无 FAIL 项却标 FAIL" in e for e in errs)


@pytest.mark.parametrize("mutate,fragment", [
    (lambda f: f.update(evidence=""), "evidence 缺失"),
    (lambda f: f.update(evidence="<回填探测回显>"), "evidence 缺失"),
    (lambda f: f.update(result="SKIP"), "result 非法"),
])
def test_check_pentest_values_rejects_bad_finding(mod, tmp_path, mutate, fragment):
    pentest = _pentest()
    mutate(pentest["findings"][0])
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("PT-01" in e and fragment in e for e in errs)


def test_check_pentest_values_warns_on_weak_roe_and_na(mod, tmp_path):
    pentest = _pentest()
    pentest["scope"]["rules_of_engagement"] = "只做探测"
    pentest["findings"][0]["result"] = "N/A"
    pentest["summary"] = {"total": 2, "pass": 1, "fail": 0, "open_issues": []}
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert errs == []
    assert any("rules_of_engagement" in w for w in warns)
    assert any("N/A 豁免项" in w for w in warns)


def test_check_pentest_values_requires_authorization_window(mod, tmp_path):
    pentest = _pentest()
    del pentest["scope"]["authorization"]
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("scope.authorization 缺失" in e for e in errs)

    pentest["scope"]["authorization"] = "<授权单号>"
    _, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_pentest_values(p, errs, warns)
    assert any("scope.authorization 仍是占位符" in e for e in errs)


# ─── ③④ 咬合 ────────────────────────────────────────────────────────


def test_check_cross_links_passes(mod, tmp_path):
    d, p = _reports(mod, tmp_path)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert errs == []
    assert warns == []


def test_check_cross_links_requires_both_directions(mod, tmp_path):
    drill = _drill()
    drill["links"]["complements"] = ""
    pentest = _pentest()
    pentest["links"]["complements"] = "pentest-cross-region.json"
    d, p = _reports(mod, tmp_path, drill=drill, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert any("③ links.complements" in e for e in errs)
    assert any("④ links.complements" in e for e in errs)


def test_check_cross_links_rejects_different_batch_field(mod, tmp_path):
    pentest = _pentest()
    pentest["links"]["same_batch_field"] = "run_id"
    d, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert any("同批次字段不一致" in e for e in errs)


def test_check_cross_links_rejects_missing_batch_value(mod, tmp_path):
    pentest = _pentest()
    del pentest["executed_at"]
    d, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert any("有一侧缺失" in e for e in errs)


def test_check_cross_links_rejects_time_skew(mod, tmp_path):
    pentest = _pentest()
    pentest["executed_at"] = "2026-12-13T16:30:00+08:00"
    d, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert any("批次不同步" in e for e in errs)


def test_check_cross_links_handles_non_iso_batch_field(mod, tmp_path):
    drill = _drill()
    drill["links"]["same_batch_field"] = "drill_id"
    pentest = _pentest()
    pentest["links"]["same_batch_field"] = "drill_id"
    d, p = _reports(mod, tmp_path, drill=drill, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    # 两边 drill_id 不同且非时间戳 → 直接判不等
    assert any("不等" in e for e in errs)

    pentest["drill_id"] = drill["drill_id"]
    d, p = _reports(mod, tmp_path, drill=drill, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert errs == []


def test_check_cross_links_checks_git_commit(mod, tmp_path):
    pentest = _pentest()
    pentest["git_commit"] = "bedbeefc0ffee"
    d, p = _reports(mod, tmp_path, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert any("git_commit 不一致" in e for e in errs)


def test_check_cross_links_warns_when_commit_missing(mod, tmp_path):
    drill = _drill()
    del drill["git_commit"]
    d, p = _reports(mod, tmp_path, drill=drill)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert errs == []
    assert any("git_commit 有一侧未回填" in w for w in warns)


def test_check_cross_links_warns_when_boundaries_do_not_name_each_other(mod, tmp_path):
    drill = _drill()
    drill["boundaries"] = ["a", "b"]
    drill["links"].pop("supersedes")
    pentest = _pentest()
    pentest["boundaries"] = ["c", "d"]
    d, p = _reports(mod, tmp_path, drill=drill, pentest=pentest)
    errs, warns = [], []
    mod.check_cross_links(d, p, 60.0, errs, warns)
    assert errs == []
    assert any("未点名 ④ 渗透" in w for w in warns)
    assert any("未点名 ③ 灾备" in w for w in warns)
    assert any("supersedes" in w for w in warns)


# ─── stamp：只补不覆盖 ──────────────────────────────────────────────


def test_stamp_fills_missing_fields(mod, tmp_path):
    drill = _drill()
    pentest = _pentest()
    for data in (drill, pentest):
        data.pop("executed_at")
        data.pop("git_commit")
        data.pop("links", None)
    d, p = _reports(mod, tmp_path, drill=drill, pentest=pentest)

    done = mod.stamp(d, p, "deadbeef1234", force=False)
    assert any("executed_at=" in line for line in done)
    assert any("git_commit=deadbeef1234" in line for line in done)
    assert d.dget("links.complements") == "pentest-cross-region.json"
    assert p.dget("links.complements") == "drill-cross-region.json"
    # 两份报告拿到同一个时间戳，天然满足同批次
    assert d.dget("executed_at") == p.dget("executed_at")


def test_stamp_keeps_existing_values_without_force(mod, tmp_path):
    d, p = _reports(mod, tmp_path)
    mod.stamp(d, p, "deadbeef1234", force=False)
    assert d.dget("executed_at") == SAME_TS
    assert d.dget("git_commit") == SAME_COMMIT


def test_stamp_force_overwrites_and_aligns_batch(mod, tmp_path):
    pentest = _pentest()
    pentest["executed_at"] = "2026-12-13T18:00:00+08:00"
    pentest["git_commit"] = "0ldc0mmit"
    d, p = _reports(mod, tmp_path, pentest=pentest)

    mod.stamp(d, p, "deadbeef1234", force=True)
    assert p.dget("git_commit") == "deadbeef1234"
    assert p.dget("executed_at") == d.dget("executed_at")


# ─── main：退出码 / JSON 输出 / 路径回退 ────────────────────────────


def _argv(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["sync_drill_meta.py", *args])


def test_main_passes_on_aligned_reports(mod, tmp_path, monkeypatch, capsys):
    _dump(tmp_path, mod)
    monkeypatch.chdir(tmp_path)
    _argv(monkeypatch, "--results-dir", str(tmp_path), "--alembic-current", HEAD)
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "FAILED" not in out


def test_main_fails_on_template_reports(mod, tmp_path, monkeypatch, capsys):
    drill = _drill()
    drill["executed_at"] = "<回填 ISO8601+08:00>"
    drill["phases"]["transfer_s"] = "<float>"
    pentest = _pentest()
    pentest["executed_at"] = "<回填 ISO8601+08:00>"
    _dump(tmp_path, mod, drill=drill, pentest=pentest)
    monkeypatch.chdir(tmp_path)
    _argv(monkeypatch, "--results-dir", str(tmp_path),
          "--alembic-current", HEAD, "--allow-placeholder")
    assert mod.main() == 1
    assert "FAILED" in capsys.readouterr().out


def test_main_json_output_is_machine_readable(mod, tmp_path, monkeypatch, capsys):
    _dump(tmp_path, mod)
    monkeypatch.chdir(tmp_path)
    _argv(monkeypatch, "--results-dir", str(tmp_path),
          "--alembic-current", HEAD, "--json")
    assert mod.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["drill"].endswith(mod.DRILL_NAME)
    assert payload["pentest"].endswith(mod.PENTEST_NAME)


def test_main_exits_2_when_reports_absent(mod, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _argv(monkeypatch, "--results-dir", str(tmp_path), "--alembic-current", HEAD)
    with pytest.raises(SystemExit) as ei:
        mod.main()
    assert ei.value.code == 2
    assert "报告缺失" in capsys.readouterr().err


def test_main_falls_back_to_iacp_anchor_for_relative_results_dir(mod, tmp_path, monkeypatch):
    # 造一个"仓库根"：<tmp>/experiments/results 里放对齐的报告，
    # 再从一个不含该目录的 cwd 里用相对路径调用，验证回退到 IACP_ROOT。
    repo_root = tmp_path / "repo"
    results = repo_root / "experiments" / "results"
    results.mkdir(parents=True)
    _dump(results, mod)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    monkeypatch.setattr(mod, "IACP_ROOT", repo_root)
    monkeypatch.chdir(elsewhere)
    _argv(monkeypatch, "--results-dir", "experiments/results", "--alembic-current", HEAD)
    assert mod.main() == 0


def test_main_stamp_then_validates(mod, tmp_path, monkeypatch, capsys):
    drill = _drill()
    pentest = _pentest()
    for data in (drill, pentest):
        data.pop("executed_at")
        data.pop("git_commit")
    _dump(tmp_path, mod, drill=drill, pentest=pentest)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "git_commit", lambda: "deadbeef1234")
    _argv(monkeypatch, "--results-dir", str(tmp_path),
          "--alembic-current", HEAD, "--stamp")
    assert mod.main() == 0

    saved = json.loads((tmp_path / mod.DRILL_NAME).read_text(encoding="utf-8"))
    assert saved["executed_at"] and saved["git_commit"] == "deadbeef1234"
    assert saved["links"]["complements"] == mod.PENTEST_NAME
    out = capsys.readouterr().out
    assert "stamp:" in out
