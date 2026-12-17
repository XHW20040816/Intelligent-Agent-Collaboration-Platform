"""方案"可落地性"确定性审计：契约 / 失败闭环 / 可验收，逐格复算，不调模型。

为什么要有它：原通过率由 rubric 判定器给出，判定标准与平台技能规范同源；答辩问
"这分数是方案能落地，还是评分器满意"时，必须有一个与 rubric 无关、可复算的第二
口径。本脚本用固定正则实现三条判据（与四维词表无关），可跑全量，用于给"真实通过
率"一个可核对的数。

三条判据（与人工盲评同一口径，见 README 附录 E）：
- C1 契约可执行：有"表+字段+约束"块，或有"HTTP 方法+路径"且邻近给出参数/状态码；
- C2 失败路径闭环：写了超时（带数值）、写了重试或降级/补偿，且"最多 N 次"与列出的
  退避间隔数不冲突；
- C3 可验收：有验收/演练语段，且该语段含可判定要素（带量纲数字，或明确的期望状态）。

口径边界（写进产物）：
- 只测"写没写、写没写全、数对不对"，不测"设计对不对"；正则必有过杀与漏检，
  因此脚本同时支持 --validate 用人工盲评的 15 张卡校准，报一致率。
- 判据表固定在文件内，任何一轮都用同一张表，不随结果调整。
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

# ── C1 契约 ────────────────────────────────────────────────────────────
DDL_BLOCK = re.compile(r"`?[a-zA-Z_][a-zA-Z0-9_]{1,40}`?\s*[（(][^()（）]{15,600}[)）]")
FIELD_LIST = re.compile(r"(字段|包含|列)[^。；\n]{0,6}[:：][^。；\n]{10,}")
# 表名 + 冒号 + 反引号字段清单（"`export_task`：`id, tenant_id, ...`"）
TABLE_FIELDS = re.compile(r"`?[a-zA-Z_][a-zA-Z0-9_]{1,40}`?\s*[:：]\s*`?[a-zA-Z_][a-zA-Z0-9_]*(?:\s*,\s*`?[a-zA-Z_][a-zA-Z0-9_]*){3,}")
CONSTRAINT = re.compile(r"UNIQUE|PRIMARY\s+KEY|唯一(键|索引|约束)|联合唯一|主键", re.IGNORECASE)
HTTP_CALL = re.compile(r"(?:GET|POST|PUT|DELETE|PATCH)\s+/[A-Za-z0-9_\-/{}.]+")
ENDPOINT = re.compile(r"`/[A-Za-z0-9_\-/{}.]+`|/healthz|/readyz|端点")
HTTP_DETAIL = re.compile(r"状态码|返回\s*\{|\b(200|201|202|204|400|401|403|404|409|429|5\d\d)\b")

# ── C2 失败闭环 ────────────────────────────────────────────────────────
TIMEOUT = re.compile(r"(超时|timeout)[^。；\n]{0,14}\d|\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|分钟|min)[^。；\n]{0,8}(?:超时|内|上限)")
RETRY = re.compile(r"(重试|retry)[^。；\n]{0,12}\d|\d+\s*次[^。；\n]{0,6}重试", re.IGNORECASE)
FALLBACK = re.compile(r"降级|兜底|fallback|死信|DLQ|补偿|回滚|熔断", re.IGNORECASE)
MAX_TIMES = re.compile(r"(?:最多|最大|至多|上限)[^\d\n]{0,10}(?:重试[^\d\n]{0,4})?(\d+)\s*次|重试次数[^\d\n]{0,6}(\d+)")
BACKOFF_SEQ = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|min|分钟|m|h|小时|天)\s*[，,、/→>\-－和及]{1,3}\s*){2,}\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|min|分钟|m|h|小时|天)"
)
INTERVAL_TOKEN = re.compile(r"\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|min|分钟|m|h|小时|天)")
ORDINAL = re.compile(r"第\s*[一二三四五六七八九十0-9]+\s*(?:次|轮|层)")

# ── C3 可验收 ──────────────────────────────────────────────────────────
ACCEPT_WORDS = re.compile(r"验收|验证|演练|断言|压测|回归测试|端到端测试|SLO|必须通过|通过标准")
DECIDABLE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|分钟|次|%|条|万|QPS|个|小时|倍)"
    r"|无重复|不重复|不丢|只落一条|只生效一次|仅生效一次|为\s*0|不超卖|可恢复|一致|不跳序|不多扣"
    r"|生效|达标|零|不出现|全部通过"
)
NUMBERED_SECTION = re.compile(r"^\s*(?:#{1,6}\s*)?\d+[、.．)）]\s*", re.MULTILINE)


def judge_table(text: str) -> bool:
    has_fields = bool(DDL_BLOCK.search(text) or FIELD_LIST.search(text) or TABLE_FIELDS.search(text))
    return has_fields and bool(CONSTRAINT.search(text))


def judge_api(text: str) -> bool:
    has_call = bool(HTTP_CALL.search(text) or ENDPOINT.search(text))
    return has_call and bool(HTTP_DETAIL.search(text))


def judge_retry_consistency(text: str) -> tuple[bool, str]:
    """'最多 N 次' 与前后 220 字内的退避间隔序列长度是否一致。无序列视为一致。

    先把"第一次 / 第 2 轮"这类序数词去掉，使"1s、第二次 2s、第三次 4s"能连成一条序列。
    """
    cleaned = ORDINAL.sub("", text)
    for m in MAX_TIMES.finditer(cleaned):
        raw = m.group(1) or m.group(2)
        if not raw:
            continue
        times = int(raw)
        window = cleaned[max(0, m.start() - 220) : m.end() + 220]
        for seq in BACKOFF_SEQ.finditer(window):
            tokens = INTERVAL_TOKEN.findall(seq.group(0))
            if len(tokens) >= 2 and len(tokens) != times:
                return False, f"最多{times}次 vs 间隔序列{len(tokens)}个"
    return True, ""


def judge_acceptance(text: str) -> bool:
    """任意一行出现验收语，且该行（或相邻一行）出现可判定要素。"""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not ACCEPT_WORDS.search(line):
            continue
        window = " ".join(lines[max(0, i - 1) : i + 2])
        if DECIDABLE.search(window):
            return True
    return False


def score(plan: str) -> dict:
    text = str(plan or "")
    consistent, conflict = judge_retry_consistency(text)
    c1 = judge_table(text) or judge_api(text)
    c2 = bool(TIMEOUT.search(text)) and bool(RETRY.search(text) or FALLBACK.search(text)) and consistent
    c3 = judge_acceptance(text)
    return {
        "C1": c1,
        "C2": c2,
        "C3": c3,
        "pass": c1 and c2 and c3,
        "retry_conflict": conflict,
    }


def load_cells(root: Path) -> list[dict]:
    cells: list[dict] = []
    for path in sorted(root.rglob("planning-*.json")):
        if "_retry" in path.parts:
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict) or "arm" not in rec or "task_id" not in rec:
            continue
        plan = str(rec.get("plan") or "")
        if not plan.strip():
            continue
        verdict = score(plan)
        cells.append(
            {
                "arm": str(rec["arm"]),
                "task_id": str(rec["task_id"]),
                "run_id": str(rec.get("run_id") or ""),
                "judge_accepted": bool(rec.get("accepted")),
                **verdict,
                "chars": len(plan),
                "file": str(path),
            }
        )
    return cells


def _rate(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


def summarize(cells: list[dict]) -> dict:
    per_arm: dict[str, dict] = {}
    for arm in sorted({c["arm"] for c in cells}):
        subset = [c for c in cells if c["arm"] == arm]
        per_arm[arm] = {
            "n": len(subset),
            "judge_pass": sum(1 for c in subset if c["judge_accepted"]),
            "judge_rate": _rate(sum(1 for c in subset if c["judge_accepted"]), len(subset)),
            "deliverable_pass": sum(1 for c in subset if c["pass"]),
            "deliverable_rate": _rate(sum(1 for c in subset if c["pass"]), len(subset)),
            "C1": _rate(sum(1 for c in subset if c["C1"]), len(subset)),
            "C2": _rate(sum(1 for c in subset if c["C2"]), len(subset)),
            "C3": _rate(sum(1 for c in subset if c["C3"]), len(subset)),
            "retry_conflict": sum(1 for c in subset if c["retry_conflict"]),
        }
    both = [c for c in cells if c["judge_accepted"] and c["pass"]]
    judge_only = [c for c in cells if c["judge_accepted"] and not c["pass"]]
    return {"total": len(cells), "both_pass": len(both), "judge_only": len(judge_only), "by_arm": per_arm}


def validate(cells: list[dict], pack: Path) -> dict:
    """用人工盲评表校准：同卡比"人工三判据"与"脚本三判据"。"""
    key = json.loads((pack / "key" / "_key.json").read_text(encoding="utf-8"))
    manual: dict[str, dict] = {}
    with (pack / "form.csv").open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            marks = {c: (row.get(c) or "").strip() == "1" for c in ("C1", "C2", "C3")}
            manual[key[row["card_id"]]["source_file"]] = marks
    by_file = {c["file"]: c for c in cells}
    rows = []
    for path, marks in manual.items():
        auto = by_file.get(path)
        if auto is None:
            continue
        rows.append(
            {
                "card": next(k for k, v in key.items() if v["source_file"] == path),
                "manual": marks,
                "auto": {c: auto[c] for c in ("C1", "C2", "C3")},
                "verdict_match": (all(marks.values()) == auto["pass"]),
                "criterion_match": sum(1 for c in ("C1", "C2", "C3") if marks[c] == auto[c]),
            }
        )
    n = len(rows)
    return {
        "n": n,
        "verdict_agree": sum(1 for r in rows if r["verdict_match"]),
        "criterion_agree": sum(r["criterion_match"] for r in rows),
        "criterion_total": 3 * n,
        "rows": rows,
    }


def render(summary: dict, check: dict | None) -> str:
    lines = [
        "| 臂 | 格数 | rubric 口径通过 | 可落地口径通过 | C1 契约 | C2 失败闭环 | C3 可验收 | 重试参数矛盾 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, row in summary["by_arm"].items():
        lines.append(
            f"| {arm} | {row['n']} | {row['judge_pass']}（{row['judge_rate']:.1%}） | "
            f"{row['deliverable_pass']}（{row['deliverable_rate']:.1%}） | {row['C1']:.0%} | "
            f"{row['C2']:.0%} | {row['C3']:.0%} | {row['retry_conflict']} |"
        )
    lines += [
        "",
        f"- rubric 口径通过 {summary['both_pass'] + summary['judge_only']} 格，其中可落地判据也通过 "
        f"{summary['both_pass']} 格（另一口径不认可 {summary['judge_only']} 格）。",
    ]
    if check:
        lines += [
            "",
            f"- 与人工盲评校准：{check['n']} 张卡，整卡结论一致 {check['verdict_agree']}/{check['n']}，"
            f"逐判据一致 {check['criterion_agree']}/{check['criterion_total']}。",
        ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="方案可落地性确定性审计（不调模型，可跑全量）")
    parser.add_argument("--root", required=True, help="实验原始记录目录")
    parser.add_argument("--out", required=True, help="输出 JSON/Markdown 的路径前缀")
    parser.add_argument("--validate", default="", help="人工盲评包目录（含 key/_key.json 与 form.csv）")
    args = parser.parse_args()

    cells = load_cells(Path(args.root))
    if not cells:
        print(f"未找到记录: {args.root}")
        return 2
    summary = summarize(cells)
    check = validate(cells, Path(args.validate)) if args.validate else None
    text = render(summary, check)
    print(text)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(
        json.dumps({"root": args.root, "summary": summary, "calibration": check, "cells": cells},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    out.with_suffix(".md").write_text(text + "\n", encoding="utf-8")
    print(f"\nsaved: {out.with_suffix('.md')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
