"""pre-commit 的后端 ruff 钩子必须覆盖 CI 的同一批路径。

CI 跑的是 ``ruff check app scripts tests tests_ops ../scripts ../agents``（在 ``iacp/backend`` 下），
钩子的 ``files`` 只写了 ``(app|scripts|tests)``：``tests_ops`` 与仓库级 ``iacp/scripts``、
``iacp/agents`` 都不在范围内。后果是本地提交"全绿"、到 CI 才红——2026-12-15 的
``tests_ops/test_sandbox_node_limits.py`` 就踩了这一脚（I001 import 顺序）。
这里把"钩子范围 ⊇ CI 范围"钉成断言，避免下次又只覆盖一半路径。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # iacp/
REPO = ROOT.parent
CONFIG = REPO / ".pre-commit-config.yaml"


def _ruff_hook_files_pattern() -> str:
    text = CONFIG.read_text(encoding="utf-8")
    block = re.search(
        r"- id: ruff\n(?P<body>(?:.*\n)*?)(?=\s*- id: |\Z)", text
    )
    assert block, "找不到 ruff 钩子"
    pattern = re.search(r"files:\s*(?P<pat>\S.*)", block.group("body"))
    assert pattern, "ruff 钩子没有 files 过滤"
    return pattern.group("pat").strip()


def test_ruff_hook_covers_every_path_ci_checks():
    pat = re.compile(_ruff_hook_files_pattern())
    # CI 的六个位置：backend 下四个 + 仓库级 scripts、agents
    for rel in (
        "iacp/backend/app/core/sandbox/verify.py",
        "iacp/backend/scripts/restore_drill.py",
        "iacp/backend/tests/test_kms.py",
        "iacp/backend/tests_ops/test_sandbox_node_limits.py",
        "iacp/scripts/lock_requirements.py",
        "iacp/agents/shared/agent_server.py",
    ):
        assert pat.search(rel), f"ruff 钩子漏了 {rel}（CI 会查，本地不会）"


def test_ruff_hook_does_not_grab_frontend_or_workflows():
    pat = re.compile(_ruff_hook_files_pattern())
    for rel in (
        "iacp/frontend/src/api/client.ts",
        ".github/workflows/ci.yml",
        "iacp/backend/Dockerfile",
    ):
        assert not pat.search(rel), f"ruff 钩子不该匹配 {rel}"


def test_ruff_hook_pins_backend_config():
    """从仓库根跑时 ruff 找不到 backend/ruff.toml，必须显式 --config 才能和 CI 同口径。"""
    text = CONFIG.read_text(encoding="utf-8")
    assert "--config iacp/backend/ruff.toml" in text
