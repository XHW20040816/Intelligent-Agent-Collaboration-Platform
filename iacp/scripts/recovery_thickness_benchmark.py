# -*- coding: utf-8 -*-
"""单缺陷注入基准：把"回路救回率 ρ"从 30 例混合缺陷测到 20 例单缺陷。

为什么单独做这一组：原有的 plan-audit 基准每例随机注入 1–3 类缺陷，救回率 1.0
是"混合难度"下的结果，看不出哪一类缺陷其实修不掉。规划质量实验里回路的救回率
又只有 1/90（首轮 87/90 已通过，没有可救的失败），样本薄到无法支撑 ρ 的估计。
本基准每例只注入**一类**缺陷、固定 4 例/类，分别统计：

    检出率 = 审计判不通过的例数 / 注入例数
    救回率 = 修复后审计通过的例数 / 审计判不通过的例数
    漏检数 = 注入了缺陷但审计仍判通过的例数（这类最危险）

口径说明（写进论文时必须带上）：这是**受控缺陷注入**，评价对象是
``app/pro/plan_audit.py`` 的审计—修复逻辑，不涉及大模型生成质量，也不外推为
"真实任务上的协同收益"。

运行：
    python iacp/scripts/recovery_thickness_benchmark.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

from plan_audit_benchmark import base_spec  # noqa: E402

from app.core.experiment_stats import wilson_interval  # noqa: E402
from app.pro.plan_audit import audit_project_plan, repair_project_plan  # noqa: E402

# 每类缺陷固定注入 4 例，共 20 例；单一缺陷才能归因到具体检查项。
KINDS = [
    "duplicate_file_owner",
    "unowned_file",
    "entry_point_not_in_tree",
    "subtask_missing_acceptance",
    "unknown_dependency",
    "dependency_cycle",
]
PER_KIND = 4


def inject_one(spec: dict, kind: str) -> None:
    """注入且只注入一类缺陷（与 plan_audit_benchmark 的注入方式保持一致）。"""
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
    else:  # pragma: no cover - 防御：新增缺陷类型必须同步注入实现
        raise ValueError(f"unknown defect kind: {kind}")


def main() -> None:
    rows = []
    per_kind: dict[str, dict[str, int]] = {}
    detected = repaired = missed = 0

    for kind in KINDS:
        stat = {"cases": 0, "detected": 0, "repaired": 0, "missed": 0}
        for index in range(PER_KIND):
            spec = base_spec()
            inject_one(spec, kind)
            before = audit_project_plan(spec)
            fixed = repair_project_plan(spec, before)
            after = audit_project_plan(fixed)
            ok_before = bool(before["passed"])
            ok_after = bool(after["passed"])
            detected += int(not ok_before)
            repaired += int((not ok_before) and ok_after)
            missed += int(ok_before)
            stat["cases"] += 1
            stat["detected"] += int(not ok_before)
            stat["repaired"] += int((not ok_before) and ok_after)
            stat["missed"] += int(ok_before)
            rows.append(
                {
                    "case": f"{kind}-{index + 1}",
                    "defect": kind,
                    "audit_before_passed": ok_before,
                    "issues_before": [i["code"] for i in before["issues"]],
                    "repaired_passed": ok_after,
                    "issues_after": [i["code"] for i in after["issues"]],
                }
            )
        per_kind[kind] = stat

    total = len(rows)
    detect_ci = wilson_interval(detected, total)
    recover_ci = wilson_interval(repaired, detected) if detected else (0.0, 0.0)
    result = {
        "benchmark": "recovery-thickness-single-defect",
        "note": (
            "受控单缺陷注入基准，每例只注入一类项目级缺陷，用于把审计—修复回路的"
            "救回率按缺陷类型拆开统计；不涉及大模型生成质量。"
        ),
        "cases": total,
        "per_kind": per_kind,
        "detection": {
            "detected": detected,
            "cases": total,
            "rate": round(detected / total, 4),
            "ci95": [round(detect_ci[0], 4), round(detect_ci[1], 4)],
        },
        "recovery": {
            "repaired": repaired,
            "detected": detected,
            "rate": round(repaired / detected, 4) if detected else 0.0,
            "ci95": [round(recover_ci[0], 4), round(recover_ci[1], 4)],
        },
        "missed": missed,
        "cases_detail": rows,
    }

    out_dir = ROOT / "experiments" / "results" / "recovery-thickness"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "recovery-thickness.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "cases_detail"}, ensure_ascii=False, indent=2))
    print("saved:", out)


if __name__ == "__main__":
    main()
