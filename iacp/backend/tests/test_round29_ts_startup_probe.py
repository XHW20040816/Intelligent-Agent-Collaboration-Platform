"""TypeScript 项目没有启动验证。

Python 侧已经能区分"超时仍存活=服务起来了"和"import 完就退出=只证明能导入"，
但 TS 分支只做 `tsc --noEmit` + `node --check`：类型正确、语法正确，express
服务照样可能一启动就崩。这里给 JS/TS 补上同样的启动探测。
"""
from __future__ import annotations

import json

import pytest

from app.core import sandbox as sandbox_mod
from app.core.sandbox import _find_js_entry, _run_node_probe

EXPRESS_SERVER = (
    "const http = require('http');\n"
    "const server = http.createServer((req, res) => res.end('ok'));\n"
    "server.listen(3000);\n"
)
PLAIN_SCRIPT = "console.log('hello');\n"


@pytest.fixture
def node_project(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "demo", "main": "server.js"}), encoding="utf-8"
    )
    (tmp_path / "server.js").write_text(EXPRESS_SERVER, encoding="utf-8")
    return tmp_path


def test_find_entry_from_package_json(node_project):
    assert _find_js_entry(node_project) == ("server.js", "")


def test_find_entry_falls_back_to_known_files(tmp_path):
    (tmp_path / "app.js").write_text(PLAIN_SCRIPT, encoding="utf-8")
    assert _find_js_entry(tmp_path) == ("app.js", "")


def test_ts_source_entry_is_flagged(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text("const x: number = 1;\n", encoding="utf-8")
    assert _find_js_entry(tmp_path) == ("src/index.ts", "ts-source")


@pytest.mark.asyncio
async def test_server_that_exits_immediately_is_failure(node_project, monkeypatch):
    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        assert args == ["node", "server.js"]
        return 0, "", ""

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    stage = await _run_node_probe(node_project, "server.js", 3)
    assert stage.ok is False
    assert any("没有开始监听" in e for e in stage.errors)


@pytest.mark.asyncio
async def test_one_shot_script_is_ok(node_project, monkeypatch):
    (node_project / "server.js").write_text(PLAIN_SCRIPT, encoding="utf-8")

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return 0, "hello\n", ""

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    stage = await _run_node_probe(node_project, "server.js", 3)
    assert stage.ok is True
    assert stage.degraded == ""


@pytest.mark.asyncio
async def test_surviving_process_counts_as_started(node_project, monkeypatch):
    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return 124, "", "执行超时"

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    stage = await _run_node_probe(node_project, "server.js", 3)
    assert stage.ok is True
    assert stage.errors == []


@pytest.mark.asyncio
async def test_port_in_use_is_degraded_not_failure(node_project, monkeypatch):
    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return 1, "", "Error: listen EADDRINUSE: address already in use :::3000"

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    stage = await _run_node_probe(node_project, "server.js", 3)
    assert stage.ok is True
    assert "端口被占用" in stage.degraded


@pytest.mark.asyncio
async def test_crash_is_failure(node_project, monkeypatch):
    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        return 1, "", "TypeError: Cannot read properties of undefined"

    monkeypatch.setattr(sandbox_mod.runtime, "_run_cmd", fake_run_cmd)
    stage = await _run_node_probe(node_project, "server.js", 3)
    assert stage.ok is False
    assert any("TypeError" in e for e in stage.errors)
