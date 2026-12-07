# -*- coding: utf-8 -*-
"""项目级计划审计与受控修复回路的单元测试。"""

from app.core.experiment_stats import mcnemar_exact
from app.pro.plan_audit import (
    audit_project_plan,
    extract_project_spec,
    repair_project_plan,
)


def _valid_spec() -> dict:
    return {
        "file_tree": ["src/main.py", "src/users.py", "tests/test_users.py"],
        "entry_points": ["src/main.py"],
        "subtasks": [
            {
                "id": "t1",
                "files": ["src/main.py", "src/users.py"],
                "depends_on": [],
                "acceptance": ["应用可启动"],
            },
            {
                "id": "t2",
                "files": ["tests/test_users.py"],
                "depends_on": ["t1"],
                "acceptance": ["单测通过"],
            },
        ],
    }


def test_valid_spec_passes():
    result = audit_project_plan(_valid_spec())
    assert result["passed"] is True
    assert result["issues"] == []


def test_duplicate_owner_is_detected_and_repaired():
    spec = _valid_spec()
    spec["subtasks"][1]["files"].append("src/users.py")
    before = audit_project_plan(spec)
    assert before["passed"] is False
    assert "duplicate_file_owner" in {i["code"] for i in before["issues"]}

    after = audit_project_plan(repair_project_plan(spec, before))
    assert after["passed"] is True


def test_unowned_file_and_entry_point_are_detected_and_repaired():
    spec = _valid_spec()
    spec["file_tree"].append("src/orphan.py")
    spec["entry_points"].append("src/cli.py")
    before = audit_project_plan(spec)
    codes = {i["code"] for i in before["issues"]}
    assert {"unowned_file", "entry_point_not_in_tree"} <= codes

    after = audit_project_plan(repair_project_plan(spec, before))
    assert after["passed"] is True


def test_missing_acceptance_and_bad_dependency_are_detected_and_repaired():
    spec = _valid_spec()
    spec["subtasks"][0]["acceptance"] = []
    spec["subtasks"][1]["depends_on"].append("t9")
    before = audit_project_plan(spec)
    codes = {i["code"] for i in before["issues"]}
    assert {"subtask_missing_acceptance", "unknown_dependency"} <= codes

    after = audit_project_plan(repair_project_plan(spec, before))
    assert after["passed"] is True


def test_dependency_cycle_is_detected_and_repaired():
    spec = _valid_spec()
    spec["subtasks"][0]["depends_on"].append("t2")
    before = audit_project_plan(spec)
    assert "dependency_cycle" in {i["code"] for i in before["issues"]}

    after = audit_project_plan(repair_project_plan(spec, before))
    assert after["passed"] is True


def test_extract_project_spec_from_fenced_json():
    text = '方案如下：\n```json\n{"project_spec": {"file_tree": ["a.py"]}}\n```\n'
    assert extract_project_spec(text) == {"file_tree": ["a.py"]}


def test_missing_project_spec_is_reported():
    result = audit_project_plan(None)
    assert result["passed"] is False
    assert result["issues"][0]["code"] == "project_spec_missing"


def test_mcnemar_exact_known_value():
    # 11 个“基线失败、修复通过”、0 个反向配对：双侧精确 p = 2 * 0.5^11
    assert abs(mcnemar_exact(11, 0) - 0.0009765625) < 1e-12
    assert mcnemar_exact(0, 0) == 1.0
