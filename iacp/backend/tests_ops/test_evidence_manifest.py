"""`iacp/evidence-manifest.json` 的完整性栅栏。

头条数字（8/90、21/90、26/90、49/211）只出现在两个地方：README 正文与这份清单。
逐格汇总（`per-cell-outcomes.json`）以 `git add -f` 例外入库，原始 `planning-*/` 逐轮记录
与 `blind-audit/` 工作目录不入库，所以清单是能在仓库内被独立数出来的证据。这里锁住三件事：

1. 270 格齐全、`(arm, task_id, repeat)` 唯一——少一格就说明生成脚本静默丢数据；
2. 每臂的可落地通过数正好是 README 写的 8 / 21 / 26，judge 口径合计 211、两口径同过 49；
3. `deliverable_pass ≡ C1∧C2∧C3`，防止有人改判据或改布尔值却不改总数。

清单是生成物：`python scripts/build_evidence_manifest.py`（`--check` 复核）；
指纹对规范化内容（CRLF→LF）计算，Windows/Linux 检出同值。
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

MANIFEST = Path(__file__).resolve().parents[2] / "evidence-manifest.json"

# 证据清单与 evidence/ 逐格数据属于实验证据包，公开仓库不分发；
# 缺少清单时这组栅栏无从校验，跳过而不是让整个 tests_ops 变红。
if not MANIFEST.exists():
    pytest.skip(
        "iacp/evidence-manifest.json 未随仓库分发（实验证据包已排除），跳过证据清单校验",
        allow_module_level=True,
    )

# README 对外口径（可落地判据）：三臂 90 格
EXPECTED_DELIVERABLE = {"baseline": 8, "baseline_rubric": 21, "extension": 26}
EXPECTED_JUDGE_TOTAL = 211
EXPECTED_BOTH = 49


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_is_complete_and_unique():
    data = _manifest()
    cells = data["cells"]
    assert len(cells) == 270, f"应为 270 格（三臂 × 30 题 × 3 次重复），实际 {len(cells)}"
    keys = {(c["arm"], c["task_id"], c["repeat"]) for c in cells}
    assert len(keys) == 270, "存在重复格：同一 (arm, task_id, repeat) 出现多次"
    assert {c["arm"] for c in cells} == set(EXPECTED_DELIVERABLE)


def test_manifest_matches_readme_headline_numbers():
    cells = _manifest()["cells"]
    deliverable = Counter(c["arm"] for c in cells if c["deliverable_pass"])
    assert dict(deliverable) == EXPECTED_DELIVERABLE
    judge_pass = [c for c in cells if c["judge_pass"]]
    assert len(judge_pass) == EXPECTED_JUDGE_TOTAL, "rubric 口径放行数应为 211/270"
    both = [c for c in judge_pass if c["deliverable_pass"]]
    assert len(both) == EXPECTED_BOTH, "两口径同时通过应为 49（211 格里 23.2%）"


def test_deliverable_pass_is_and_of_three_criteria():
    for cell in _manifest()["cells"]:
        anded = bool(cell["C1"]) and bool(cell["C2"]) and bool(cell["C3"])
        assert bool(cell["deliverable_pass"]) is anded, (
            f"{cell['arm']}/{cell['task_id']}/{cell['repeat']}："
            "deliverable_pass 与 C1∧C2∧C3 不一致"
        )


def test_file_fingerprints_are_well_formed():
    data = _manifest()
    assert data["schema_version"] == 2
    assert data["hash_normalization"] == "utf-8-lf", "指纹必须声明 CRLF→LF 规范化"
    files = data["files"]
    assert files, "清单必须记录证据文件指纹"
    for entry in files:
        assert len(entry["sha256"]) == 64 and entry["bytes"] > 0, entry["path"]

    # 源文件按设计不入库：清单一律记录路径，`source_available` 说明它是否在本地；
    # 没在本地时 files 里就没有该项，不能编一个 sha256 顶上。
    block = data["deliverability"]
    assert block["source"] == "experiments/blind-audit/deliverability/planning-v4.json"
    assert isinstance(block["source_available"], bool)
    has_entry = any(e["path"] == block["source"] for e in files)
    assert has_entry is block["source_available"], "source_available 与 files 是否含该文件不一致"
    if not block["source_available"]:
        assert block.get("source_note"), "源文件缺失时必须写清原因"


def test_fingerprints_match_repo_files():
    """清单里的 sha256 必须能在当前检出上重算出来（CRLF/LF 都应成立）。"""
    base = MANIFEST.parent
    for entry in _manifest()["files"]:
        path = base / entry["path"]
        assert path.is_file(), f"{entry['path']} 在仓库里不存在"
        data = path.read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(data).hexdigest() == entry["sha256"], (
            f"{entry['path']} 指纹与文件不符"
        )
        assert len(data) == entry["bytes"]
