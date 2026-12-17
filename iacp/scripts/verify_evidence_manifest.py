#!/usr/bin/env python
"""独立核验 `iacp/evidence-manifest.json`：文件指纹 + 270 格逐格计数。

为什么单独一个脚本：`audit_plan_deliverability.py` 与 `build_evidence_manifest.py` 都要
**原始实验记录**才能重算，而原始记录（含模型原文，单轮几十 MB）不入库；审计者只有仓库。
这个脚本只用清单本身 + 入库的证据文件，回答两个问题：

1. 清单里写的那几个 sha256，对我手上这份检出的文件成不成立？
   指纹按规范化内容（CRLF→LF）比对，所以 Windows（CRLF）与 Linux（LF）检出都能过；
   文件不在本地时回落到 `git show HEAD:iacp/<path>`；两处都没有就报"源文件未分发"。
2. 270 格布尔值能不能数出清单自己写的小计（8/90、21/90、26/90、49/211）？
   顺带复核 `deliverable_pass ≡ C1∧C2∧C3`，防止改判据不改总数。

用法（在 `iacp/` 下）：
    python scripts/verify_evidence_manifest.py            # 核验，缺源文件只警告
    python scripts/verify_evidence_manifest.py --strict   # 缺源文件也算失败（CI 用）
    python scripts/verify_evidence_manifest.py --json     # 机器可读输出

退出码：0 = 通过；1 = 指纹不符或计数不一致（`--strict` 下缺源文件也算）；2 = 清单读不到。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]  # iacp/
MANIFEST = ROOT / "evidence-manifest.json"


def canonical_bytes(data: bytes) -> bytes:
    """CRLF 折成 LF；与 build_evidence_manifest.py 的指纹口径保持一致。"""
    return data.replace(b"\r\n", b"\n")


def digest_of(data: bytes) -> tuple[str, int]:
    normalized = canonical_bytes(data)
    return hashlib.sha256(normalized).hexdigest(), len(normalized)


def locate(rel: str, root: Path, use_git: bool) -> tuple[bytes, str] | None:
    """按 磁盘 → git HEAD 的顺序找文件；返回 (原始字节, 来源)。"""
    path = root / rel
    if path.is_file():
        return path.read_bytes(), "disk"
    if not use_git:
        return None
    # 路径在 git 里是"仓库根相对"的，而 root 可能是仓库根下的 iacp/，
    # 所以先问仓库根在哪，再折算相对路径；折算不出来就放弃 git 回落。
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            check=False,
        )
        if top.returncode != 0:
            return None
        repo_root = Path(top.stdout.decode("utf-8", "replace").strip()).resolve()
        git_rel = path.resolve().relative_to(repo_root).as_posix()
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"HEAD:{git_rel}"],
            capture_output=True,
            check=False,
        )
    except (OSError, ValueError):
        return None
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout, "git HEAD"
    return None


def _check_files(
    manifest: dict[str, Any], root: Path, use_git: bool
) -> list[dict[str, Any]]:
    rows = []
    for entry in manifest.get("files", []):
        rel = entry["path"]
        found = locate(rel, root, use_git)
        if found is None:
            rows.append(
                {
                    "path": rel,
                    "status": "missing",
                    "source": "",
                    "expected": entry["sha256"],
                }
            )
            continue
        data, source = found
        sha, size = digest_of(data)
        ok = sha == entry["sha256"] and size == entry.get("bytes", size)
        rows.append(
            {
                "path": rel,
                "status": "ok" if ok else "mismatch",
                "source": source,
                "expected": entry["sha256"],
                "actual": sha,
                "expected_bytes": entry.get("bytes"),
                "actual_bytes": size,
            }
        )
    return rows


def _check_counts(manifest: dict[str, Any]) -> dict[str, Any]:
    cells = manifest.get("cells") or []
    block = manifest.get("deliverability") or {}
    declared = block.get("by_arm") or {}
    computed: dict[str, dict[str, int]] = {}
    problems: list[str] = []
    for cell in cells:
        arm = str(cell.get("arm"))
        row = computed.setdefault(arm, {"n": 0, "judge_pass": 0, "deliverable_pass": 0})
        row["n"] += 1
        row["judge_pass"] += int(bool(cell.get("judge_pass")))
        row["deliverable_pass"] += int(bool(cell.get("deliverable_pass")))
        if all(k in cell for k in ("C1", "C2", "C3")):
            anded = bool(cell["C1"]) and bool(cell["C2"]) and bool(cell["C3"])
            if anded is not bool(cell.get("deliverable_pass")):
                problems.append(
                    f"{arm}/{cell.get('task_id')}/{cell.get('repeat')}：deliverable_pass 与 C1∧C2∧C3 不一致"
                )

    for arm, row in sorted(computed.items()):
        want = declared.get(arm)
        if not want:
            problems.append(f"臂 {arm} 有逐格数据但清单没有小计")
            continue
        for key in ("n", "judge_pass", "deliverable_pass"):
            if int(want.get(key, -1)) != row[key]:
                problems.append(
                    f"臂 {arm} 的 {key}：清单 {want.get(key)} ≠ 逐格重数 {row[key]}"
                )

    for arm in sorted(set(declared) - set(computed)):
        problems.append(f"臂 {arm} 有小计但没有逐格数据")

    judge_total = sum(r["judge_pass"] for r in computed.values())
    deliverable_total = sum(r["deliverable_pass"] for r in computed.values())
    both = sum(
        1
        for c in cells
        if bool(c.get("judge_pass")) and bool(c.get("deliverable_pass"))
    )
    totals = block.get("totals") or {}
    if int(totals.get("cells", -1)) != len(cells):
        problems.append(f"totals.cells：清单 {totals.get('cells')} ≠ 实际 {len(cells)}")
    if int(totals.get("both_pass", -1)) != both:
        problems.append(
            f"totals.both_pass：清单 {totals.get('both_pass')} ≠ 重数 {both}"
        )
    if int(totals.get("judge_only", -1)) != judge_total - both:
        problems.append(
            f"totals.judge_only：清单 {totals.get('judge_only')} ≠ 重数 {judge_total - both}"
        )

    return {
        "ok": not problems,
        "cells": len(cells),
        "judge_total": judge_total,
        "deliverable_total": deliverable_total,
        "both": both,
        "by_arm": computed,
        "problems": problems,
    }


def verify(
    manifest: dict[str, Any], root: Path = ROOT, use_git: bool = True
) -> dict[str, Any]:
    files = _check_files(manifest, root, use_git)
    counts = _check_counts(manifest)
    block = manifest.get("deliverability") or {}
    missing = [row["path"] for row in files if row["status"] == "missing"]
    source = str(block.get("source") or "")
    source_available = bool(block.get("source_available", True))
    if source and not source_available:
        # 源文件已声明不在本地：不算"清单没说清"，单独列为已知缺口
        source_missing = True
    else:
        source_missing = any(path == source for path in missing)
    return {
        "files": files,
        "counts": counts,
        "source": source,
        "source_available": source_available,
        "source_missing": source_missing,
        "missing": missing,
        # 缺失 ≠ 不一致：源文件按设计不入库，缺失只在 --strict 下判失败
        "ok": counts["ok"] and not any(row["status"] == "mismatch" for row in files),
    }


def render(report: dict[str, Any]) -> str:
    lines = ["[verify] 文件指纹（规范化 CRLF→LF）"]
    for row in report["files"]:
        if row["status"] == "ok":
            lines.append(
                f"  OK        {row['path']}  ({row['actual_bytes']} B, {row['source']})"
            )
        elif row["status"] == "mismatch":
            lines.append(
                f"  不一致    {row['path']}  "
                f"期望 {row['expected'][:12]}…/{row['expected_bytes']} B，"
                f"实际 {row['actual'][:12]}…/{row['actual_bytes']} B（{row['source']}）"
            )
        else:
            lines.append(f"  缺失      {row['path']}（磁盘与 git HEAD 都没有）")

    counts = report["counts"]
    lines.append("")
    lines.append(f"[verify] 逐格计数（{counts['cells']} 格）")
    for arm, row in sorted(counts["by_arm"].items()):
        lines.append(
            f"  {arm:<16} 可落地 {row['deliverable_pass']}/{row['n']}  "
            f"rubric {row['judge_pass']}/{row['n']}"
        )
    lines.append(
        f"  合计：rubric 放行 {counts['judge_total']}，两口径同过 {counts['both']}"
    )
    for problem in counts["problems"]:
        lines.append(f"  ✗ {problem}")

    source = report["source"]
    if source and not report["source_available"]:
        lines.append("")
        lines.append(
            f"[verify] 已知缺口：{source} 不在本地，清单已标 source_available=false"
        )
    lines.append("")
    if report["ok"]:
        lines.append("[verify] 结论：指纹与计数一致（逐格布尔值可独立重数）")
    else:
        lines.append("[verify] 结论：存在不一致，见上")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="核验 evidence-manifest.json 的指纹与逐格计数"
    )
    parser.add_argument("--manifest", default=str(MANIFEST), help="清单路径")
    parser.add_argument(
        "--root", default=str(ROOT), help="仓库根（iacp/），用于定位证据文件"
    )
    parser.add_argument(
        "--no-git", action="store_true", help="不回落 git HEAD，只看磁盘"
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="证据文件缺失也算失败（默认只警告，因为源文件按设计不入库）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    manifest_path = Path(args.manifest)
    if not manifest_path.is_file():
        print(f"[verify] 清单不存在：{manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    report = verify(manifest, Path(args.root), use_git=not args.no_git)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))

    if not report["ok"]:
        return 1
    if args.strict and (report["missing"] or report["source_missing"]):
        print("[verify] --strict：证据文件缺失按失败处理", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
