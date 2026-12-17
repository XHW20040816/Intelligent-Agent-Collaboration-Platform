"""`scripts/verify_evidence_manifest.py` 的行为测试。

这个脚本是"审计者手上只有仓库"时唯一的核验入口，所以它自己不能糊弄：
指纹要跨换行（Windows CRLF / Linux LF）成立，计数要能重数出清单写的小计，
文件缺失要如实报"未分发"而不是判成"数字错了"。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_evidence_manifest.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "verify_evidence_manifest_mod", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["verify_evidence_manifest_mod"] = module
    return module


def _cell(arm: str, idx: int, judge: bool, deliverable: bool) -> dict:
    return {
        "arm": arm,
        "task_id": f"task-{idx}",
        "repeat": "rep-1",
        "judge_pass": judge,
        "deliverable_pass": deliverable,
        "C1": deliverable,
        "C2": deliverable,
        "C3": deliverable,
    }


def _manifest_for(payload: bytes, cells: list[dict], available: bool = True) -> dict:
    entry = {
        "path": "experiments/results/demo/per-cell-outcomes.json",
        "sha256": hashlib.sha256(payload.replace(b"\r\n", b"\n")).hexdigest(),
        "bytes": len(payload.replace(b"\r\n", b"\n")),
        "cells": len(cells),
    }
    by_arm: dict[str, dict[str, int]] = {}
    for cell in cells:
        row = by_arm.setdefault(
            cell["arm"], {"n": 0, "judge_pass": 0, "deliverable_pass": 0}
        )
        row["n"] += 1
        row["judge_pass"] += int(cell["judge_pass"])
        row["deliverable_pass"] += int(cell["deliverable_pass"])
    judge_total = sum(r["judge_pass"] for r in by_arm.values())
    both = sum(1 for c in cells if c["judge_pass"] and c["deliverable_pass"])
    return {
        "schema_version": 2,
        "hash_normalization": "utf-8-lf",
        "files": [entry] if available else [],
        "deliverability": {
            "source": "experiments/results/demo/per-cell-outcomes.json",
            "source_available": available,
            "totals": {
                "cells": len(cells),
                "both_pass": both,
                "judge_only": judge_total - both,
            },
            "by_arm": by_arm,
        },
        "cells": cells,
    }


def _write(tmp_path: Path, manifest: dict, payload: bytes | None = None) -> Path:
    root = tmp_path / "iacp"
    root.mkdir(parents=True, exist_ok=True)
    target = root / "experiments/results/demo/per-cell-outcomes.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if payload is not None:
        target.write_bytes(payload)
    path = root / "evidence-manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


def test_digest_is_line_ending_agnostic():
    module = _load()
    lf = b'{"a": 1}\n{"b": 2}\n'
    crlf = lf.replace(b"\n", b"\r\n")
    assert module.digest_of(lf) == module.digest_of(crlf)


def test_verify_passes_on_crlf_checkout(tmp_path):
    module = _load()
    cells = [_cell("baseline", 1, False, False), _cell("extension", 2, True, True)]
    payload = b'{"cells": []}\r\n'
    manifest = _manifest_for(payload, cells)
    root = _write(tmp_path, manifest, payload)

    report = module.verify(manifest, root, use_git=False)
    assert report["ok"] is True
    assert report["files"][0]["status"] == "ok"
    assert report["files"][0]["source"] == "disk"


def test_verify_flags_hash_mismatch(tmp_path):
    module = _load()
    cells = [_cell("baseline", 1, False, False)]
    payload = b'{"cells": []}\n'
    manifest = _manifest_for(payload, cells)
    root = _write(tmp_path, manifest, b'{"cells": [1]}\n')

    report = module.verify(manifest, root, use_git=False)
    assert report["ok"] is False
    assert report["files"][0]["status"] == "mismatch"


def test_verify_flags_count_mismatch():
    module = _load()
    cells = [_cell("baseline", 1, True, False), _cell("baseline", 2, True, True)]
    manifest = _manifest_for(b"{}\n", cells)
    manifest["deliverability"]["by_arm"]["baseline"]["deliverable_pass"] = 2  # 篡改

    report = module.verify(manifest, Path("."), use_git=False)
    assert report["counts"]["ok"] is False
    assert any("deliverable_pass" in p for p in report["counts"]["problems"])


def test_verify_flags_criterion_disagreement():
    module = _load()
    cells = [_cell("baseline", 1, True, True)]
    cells[0]["deliverable_pass"] = False  # 与 C1∧C2∧C3 矛盾
    manifest = _manifest_for(b"{}\n", cells)

    report = module.verify(manifest, Path("."), use_git=False)
    assert any("C1∧C2∧C3" in p for p in report["counts"]["problems"])


def test_missing_source_is_warning_unless_strict(tmp_path):
    module = _load()
    cells = [_cell("baseline", 1, True, True)]
    manifest = _manifest_for(b"{}\n", cells, available=False)
    root = _write(tmp_path, manifest, None)
    args = ["--root", str(root), "--manifest", str(root / "evidence-manifest.json")]

    assert module.main(args) == 0
    assert module.main([*args, "--strict"]) == 1


def test_missing_manifest_returns_2(tmp_path):
    module = _load()
    code = module.main(
        ["--manifest", str(tmp_path / "nope.json"), "--root", str(tmp_path)]
    )
    assert code == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
def test_git_head_fallback(tmp_path):
    module = _load()
    payload = b'{"cells": []}\n'
    cells = [_cell("baseline", 1, True, True)]
    manifest = _manifest_for(payload, cells)
    root = _write(tmp_path, manifest, payload)
    rel = "experiments/results/demo/per-cell-outcomes.json"
    for cmd in (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed"],
    ):
        result = subprocess.run(cmd, cwd=root, capture_output=True)
        assert result.returncode == 0, result.stderr
    (root / rel).unlink()

    report = module.verify(manifest, root, use_git=True)
    assert report["files"][0]["status"] == "ok"
    assert report["files"][0]["source"] == "git HEAD"
