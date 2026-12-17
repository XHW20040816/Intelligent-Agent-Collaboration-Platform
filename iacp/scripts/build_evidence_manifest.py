#!/usr/bin/env python
"""把"头条数字"的证据压成一份可独立核验的清单（`iacp/evidence-manifest.json`）。

背景：`experiments/results/` 与 `experiments/blind-audit/` 在 `iacp/.gitignore` 里**默认整体排除**，
例外是聚合层证据（`results/*/per-cell-outcomes.json` 这类剔除模型原文的逐格汇总，单份约 100 KB），
用 `git add -f` 强制入库；原始 `planning-*/planning/` 逐轮记录（含模型原文、单轮几十 MB）与
`blind-audit/` 工作目录不入库。所以审计者拿到的仓库里，能直接数的就是这份清单里的 270 格布尔值。

这个脚本把两样东西固定下来：

1. **文件指纹**：每份证据文件的 sha256 + 字节数，用来确认"我看到的数字出自哪份文件"。
   指纹对**规范化内容**计算（把 CRLF 折成 LF 再哈希），因此 Windows 检出（CRLF）与
   Linux 检出（LF）得到同一个值——否则清单在换行不同的机器上永远验不过；
2. **逐格判定**：270 格（三臂 × 90 题）的 judge_pass / deliverable_pass 布尔值，
   以及每臂的小计。有了它，README 里的 8/90、21/90、26/90 与 49/211 可以直接用
   `jq`/Excel 数出来，不需要重跑流水线。

用法（在 `iacp/` 下）：
    python scripts/build_evidence_manifest.py            # 生成清单（有源文件时重算逐格判定）
    python scripts/build_evidence_manifest.py --check     # 只校验现有清单与文件是否一致
    python scripts/verify_evidence_manifest.py           # 独立核验：指纹 + 逐格计数

清单本身**入库**，是仓库里唯一携带逐格判定的文件；它不含任何用户数据或模型输出正文，
只有布尔值与计数。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]  # iacp/
MANIFEST = ROOT / "evidence-manifest.json"
DELIVERABILITY = ROOT / "experiments/blind-audit/deliverability/planning-v4.json"
PER_CELL_GLOB = "experiments/*/per-cell-outcomes.json"
SCHEMA_VERSION = 2
# 指纹对规范化内容计算：CRLF 折成 LF。否则同一份 JSON 在 Windows 检出
# （core.autocrlf=true）与 Linux 检出上得到两个 sha256，清单跨平台永远验不过。
HASH_NORMALIZATION = "utf-8-lf"


def _canonical(data: bytes) -> bytes:
    """把 CRLF 折成 LF；只用于指纹，不写回文件。"""
    return data.replace(b"\r\n", b"\n")


def _sha256(path: Path) -> tuple[str, int]:
    """返回 (规范化内容的 sha256, 规范化字节数)。"""
    data = _canonical(path.read_bytes())
    return hashlib.sha256(data).hexdigest(), len(data)


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


_REPEAT_RE = re.compile(r"rep-\d+")


def _repeat_of(raw_path: str) -> str:
    """从源文件的产物路径里取重复轮次（`.../rep-2/shard-1/...`）。"""
    match = _REPEAT_RE.search(str(raw_path).replace("\\", "/"))
    return match.group(0) if match else ""


def _file_entry(path: Path, cells: int | None = None) -> dict[str, Any]:
    sha, size = _sha256(path)
    entry: dict[str, Any] = {"path": _rel(path), "sha256": sha, "bytes": size}
    if cells is not None:
        entry["cells"] = cells
    return entry


def _deliverability_block() -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """返回 (deliverability 块, 270 格, 源文件是否在本地)。

    源文件是 `blind-audit/deliverability/planning-v4.json`（audit 脚本产物，含被剔除的
    模型原文，不入库）。它不在本地时**不伪造指纹**：逐格布尔值沿用已入库清单，
    `source_available` 明确标 false，让审计者一眼看出"数可核、源文件不在仓库"。
    """
    if DELIVERABILITY.is_file():
        data = json.loads(DELIVERABILITY.read_text(encoding="utf-8"))
        summary = data["summary"]
        cells = []
        for cell in data["cells"]:
            # 源文件里 `pass` 就是"可落地口径通过"、`judge_accepted` 是 rubric 口径，
            # 且 pass ≡ C1∧C2∧C3（脚本 --check 时会复核这一点）。这里换成自解释的名字，
            # 免得审计者对着 `pass` 猜它是哪个口径。
            row = {
                "arm": cell.get("arm"),
                "task_id": cell.get("task_id"),
                "repeat": _repeat_of(cell.get("file", "")),
                "judge_pass": bool(cell.get("judge_accepted")),
                "deliverable_pass": bool(cell.get("pass")),
            }
            # 三条判据逐条留痕：审计者可以单独质疑 C1/C2/C3 中的任一条
            for key in ("C1", "C2", "C3"):
                if key in cell:
                    row[key] = bool(cell[key])
            cells.append(row)
        cells.sort(key=lambda r: (str(r["arm"]), str(r["task_id"]), str(r["repeat"])))
        block = {
            "source": _rel(DELIVERABILITY),
            "source_available": True,
            "totals": {
                "cells": summary["total"],
                "both_pass": summary["both_pass"],
                "judge_only": summary["judge_only"],
            },
            "by_arm": {
                arm: {
                    "n": values["n"],
                    "judge_pass": values["judge_pass"],
                    "deliverable_pass": values["deliverable_pass"],
                }
                for arm, values in sorted(summary["by_arm"].items())
            },
        }
        return block, cells, True

    current = _load_existing_manifest()
    if not current or not current.get("cells"):
        raise FileNotFoundError(str(DELIVERABILITY))
    block = dict(current["deliverability"])
    block["source_available"] = False
    block["source_note"] = (
        "生成时源文件不在本地：逐格布尔值沿用上一版清单，未重新判定；"
        "需要重判时先跑 scripts/audit_plan_deliverability.py 生成源文件。"
    )
    return block, list(current["cells"]), False


def _load_existing_manifest() -> dict[str, Any] | None:
    if not MANIFEST.is_file():
        return None
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def build() -> dict[str, Any]:
    deliverability, cells, source_available = _deliverability_block()
    per_cell = []
    for path in sorted(ROOT.glob(PER_CELL_GLOB)):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            count = int(payload.get("cells_total") or len(payload.get("cells", [])))
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            count = None
        per_cell.append(_file_entry(path, count))
    files = list(per_cell)
    if source_available:
        files.append(_file_entry(DELIVERABILITY, len(cells)))
    return {
        "schema_version": SCHEMA_VERSION,
        "hash_normalization": HASH_NORMALIZATION,
        "note": (
            "由 scripts/build_evidence_manifest.py 生成，勿手改。逐格判定为布尔值，"
            "不含模型输出正文；sha256 对规范化内容（CRLF→LF）计算，Windows/Linux 检出同值。"
            "用 scripts/verify_evidence_manifest.py 复核指纹与 270 格计数。"
        ),
        "files": files,
        "deliverability": deliverability,
        "cells": cells,
    }


def _strip_volatile(manifest: dict[str, Any]) -> dict[str, Any]:
    """比较时忽略 note 之类的描述性字段变化，只看指纹与判定。"""
    return {
        "schema_version": manifest.get("schema_version"),
        "hash_normalization": manifest.get("hash_normalization"),
        "files": manifest.get("files"),
        "deliverability": manifest.get("deliverability"),
        "cells": manifest.get("cells"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="只核对现有清单与本地证据文件是否一致（不写文件）",
    )
    args = parser.parse_args(argv)

    try:
        fresh = build()
    except FileNotFoundError:
        print(
            f"[manifest] 缺少 {_rel(DELIVERABILITY)}，且没有可沿用的已入库清单：先跑 "
            "scripts/audit_plan_deliverability.py 生成逐格判定",
            file=sys.stderr,
        )
        return 2

    if not fresh["deliverability"].get("source_available", True):
        print(
            f"[manifest] 警告：{fresh['deliverability']['source']} 不在本地，"
            f"逐格布尔值沿用已入库清单（{len(fresh['cells'])} 格），未重新判定",
            file=sys.stderr,
        )

    if args.check:
        if not MANIFEST.is_file():
            print(f"[manifest] {MANIFEST.name} 不存在，请先不带 --check 生成", file=sys.stderr)
            return 2
        current = json.loads(MANIFEST.read_text(encoding="utf-8"))
        if _strip_volatile(current) == _strip_volatile(fresh):
            print(f"[manifest] 一致：{len(fresh['cells'])} 格判定与文件指纹均未变")
            return 0
        print("[manifest] 不一致：证据文件或清单已被改动，需要重新生成", file=sys.stderr)
        return 1

    MANIFEST.write_text(
        json.dumps(fresh, ensure_ascii=False, indent=1, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    arms = fresh["deliverability"]["by_arm"]
    detail = " / ".join(
        f"{arm} {values['deliverable_pass']}/{values['n']}" for arm, values in arms.items()
    )
    print(f"[manifest] 写出 {_rel(MANIFEST)}：{len(fresh['cells'])} 格（{detail}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
