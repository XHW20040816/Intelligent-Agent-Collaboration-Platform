# -*- coding: utf-8 -*-
"""受控项目级一致性基准：验证“审计—修复”回路。

不是真实模型实验，而是缺陷注入基准：生成 30 个含文件树/归属/入口点/依赖
缺陷的 project_spec，比较“单次规划（无审计）”与“规划 + 项目级审计—修复”
的项目级一致性通过率。用于回答“编排除了提示词之外还多做了什么”。

运行：
    python iacp/scripts/plan_audit_benchmark.py
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

# 必须先插 sys.path 再导入 app.*，否则脚本在仓库根目录直接跑会 ModuleNotFoundError
from app.core.experiment_stats import mcnemar_exact, wilson_interval  # noqa: E402
from app.pro.plan_audit import audit_project_plan, repair_project_plan  # noqa: E402


def base_spec() -> dict:
    return {
        "language": "python",
        "framework": "fastapi",
        "file_tree": [
            "src/main.py",
            "src/api/users.py",
            "src/services/user_service.py",
            "src/models/user.py",
            "tests/test_users.py",
            "README.md",
        ],
        "entry_points": ["src/main.py"],
        "subtasks": [
            {
                "id": "t1",
                "files": ["src/main.py", "src/api/users.py"],
                "depends_on": [],
                "acceptance": ["应用可启动", "注册/登录接口通过契约测试"],
            },
            {
                "id": "t2",
                "files": ["src/services/user_service.py", "src/models/user.py"],
                "depends_on": ["t1"],
                "acceptance": ["服务层单测通过", "模型迁移可回滚"],
            },
            {
                "id": "t3",
                "files": ["tests/test_users.py", "README.md"],
                "depends_on": ["t2"],
                "acceptance": ["测试覆盖注册/登录", "README 含启动命令"],
            },
        ],
    }


def inject(spec: dict, rng: random.Random) -> list[str]:
    """随机注入 1-3 类项目级缺陷，返回缺陷类型。"""
    kinds = [
        "duplicate_file_owner",
        "unowned_file",
        "entry_point_not_in_tree",
        "subtask_missing_acceptance",
        "unknown_dependency",
        "dependency_cycle",
    ]
    chosen = rng.sample(kinds, k=rng.randint(1, 3))
    for kind in chosen:
        if kind == "duplicate_file_owner":
            spec["subtasks"][1]["files"].append("src/main.py")
        elif kind == "unowned_file":
            spec["file_tree"].append("src/utils/helper.py")
        elif kind == "entry_point_not_in_tree":
            spec["entry_points"].append("src/cli.py")
        elif kind == "subtask_missing_acceptance":
            spec["subtasks"][1]["acceptance"] = []
        elif kind == "unknown_dependency":
            spec["subtasks"][2]["depends_on"].append("t9")
        elif kind == "dependency_cycle":
            spec["subtasks"][0]["depends_on"].append("t3")
    return chosen


def main() -> None:
    rng = random.Random(20261207)
    total = 30
    cases = []
    baseline_pass = 0
    repaired_pass = 0
    b = c = 0

    for index in range(total):
        spec = base_spec()
        if rng.random() < 0.5:
            defects = inject(spec, rng)
        else:
            defects = []
        before = audit_project_plan(spec)
        after = audit_project_plan(repair_project_plan(spec, before))
        base_ok = bool(before["passed"])
        fix_ok = bool(after["passed"])
        baseline_pass += int(base_ok)
        repaired_pass += int(fix_ok)
        if not base_ok and fix_ok:
            b += 1
        if base_ok and not fix_ok:
            c += 1
        cases.append(
            {
                "case": index + 1,
                "injected": defects,
                "baseline_passed": base_ok,
                "repaired_passed": fix_ok,
                "issues_before": [i["code"] for i in before["issues"]],
                "issues_after": [i["code"] for i in after["issues"]],
            }
        )

    p_value = mcnemar_exact(b, c)
    base_ci = wilson_interval(baseline_pass, total)
    fix_ci = wilson_interval(repaired_pass, total)
    result = {
        "benchmark": "plan-audit-controlled-defect-injection",
        "note": (
            "受控缺陷注入基准，不是真实大模型质量实验；用于验证项目级审计—修复"
            "回路能否发现并修复文件归属、入口点、验收条件与依赖图缺陷。"
        ),
        "seed": 20261207,
        "cases": total,
        "baseline": {
            "passed": baseline_pass,
            "total": total,
            "rate": round(baseline_pass / total, 4),
            "ci95": [round(base_ci[0], 4), round(base_ci[1], 4)],
        },
        "audit_repair": {
            "passed": repaired_pass,
            "total": total,
            "rate": round(repaired_pass / total, 4),
            "ci95": [round(fix_ci[0], 4), round(fix_ci[1], 4)],
        },
        "mcnemar": {"baseline_fail_repair_pass": b, "baseline_pass_repair_fail": c, "p_value": p_value},
        "cases_detail": cases,
    }

    out_dir = ROOT / "experiments" / "results" / "plan-audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "plan-audit-benchmark.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "cases_detail"}, ensure_ascii=False, indent=2))
    print("saved:", out)


if __name__ == "__main__":
    main()
