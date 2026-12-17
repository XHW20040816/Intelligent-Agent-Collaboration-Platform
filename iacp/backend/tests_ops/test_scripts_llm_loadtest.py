"""LLM 全链路压测脚本的行为测试。

断言落在"报告数字对不对、失败怎么计、退出码是否符合门禁"上：
压测结果会被当成性能证据写进文档，算错一个口径比跑不起来更危险。
桩服务只监听 127.0.0.1，本目录仍然不依赖任何外部服务。
"""
from __future__ import annotations

import json
import math
import sys
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def _load():
    import importlib

    return importlib.import_module("scripts.llm_loadtest")


class _BodyHandler(BaseHTTPRequestHandler):
    """返回固定状态码/响应体的最小桩，用于覆盖响应契约校验分支。"""

    status = 200
    body = b"{}"

    def do_POST(self):  # noqa: N802 - http.server 约定
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        return


def _serve(status: int = 200, body: bytes = b"{}"):
    handler = type("_H", (_BodyHandler,), {"status": status, "body": body})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_percentile_matches_linear_interpolation():
    load = _load()
    assert math.isnan(load.percentile([], 50))
    assert load.percentile([0.1], 95) == pytest.approx(0.1)
    assert load.percentile([0.0, 10.0], 50) == pytest.approx(5.0)
    assert load.percentile([0.0, 10.0], 95) == pytest.approx(9.5)


def test_load_result_zero_metrics():
    load = _load()
    result = load.LoadResult()
    assert result.failure_rate == 0.0
    assert result.qps == 0.0
    summary = result.summary()
    assert summary["total"] == 0
    assert math.isnan(summary["p50_ms"])


def test_build_payload_contract():
    load = _load()
    payload = load.build_payload("你好")
    assert payload["messages"] == [{"role": "user", "content": "你好"}]
    assert payload["temperature"] == 0.3


@pytest.mark.asyncio
async def test_run_load_against_local_stub():
    load = _load()
    server, base = load.start_stub(delay_ms=0)
    try:
        result = await load.run_load(
            f"{base}/api/v1/llm/chat",
            load.build_payload("x"),
            total=9,
            concurrency=3,
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.total == 9
    assert result.success == 9
    assert result.failure == 0
    assert len(result.latencies) == 9
    assert result.qps > 0
    # 本地桩固定延时为 0，P95 仍然必须是一个可比较的数值而不是 NaN
    assert not math.isnan(result.summary()["p95_ms"])


@pytest.mark.asyncio
async def test_run_load_counts_http_failures():
    load = _load()
    server, base = load.start_stub(delay_ms=0, fail_every=2)
    try:
        result = await load.run_load(
            f"{base}/api/v1/llm/chat",
            load.build_payload("x"),
            total=6,
            concurrency=1,
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.success == 3
    assert result.failure == 3
    assert result.errors == {"http_503": 3}
    assert result.failure_rate == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_run_load_rejects_broken_response_bodies():
    load = _load()
    bad_json, bad_json_url = _serve(body=b"not-json")
    no_content, no_content_url = _serve(body=b'{"ok": 1}')
    try:
        invalid = await load.run_load(
            f"{bad_json_url}/x", load.build_payload("x"), total=2, concurrency=2, timeout=5
        )
        missing = await load.run_load(
            f"{no_content_url}/x", load.build_payload("x"), total=2, concurrency=2, timeout=5
        )
    finally:
        for server in (bad_json, no_content):
            server.shutdown()
            server.server_close()

    assert invalid.failure == 2
    assert invalid.errors == {"invalid_json": 2}
    assert missing.failure == 2
    assert missing.errors == {"missing_content": 2}


@pytest.mark.asyncio
async def test_run_load_counts_transport_errors():
    load = _load()
    # 端口 1 上没有服务：连接被拒绝应计为传输失败而非抛异常
    result = await load.run_load(
        "http://127.0.0.1:1/api/v1/llm/chat",
        load.build_payload("x"),
        total=2,
        concurrency=2,
        timeout=2,
    )
    assert result.failure == 2
    # 具体异常类型随 httpx/网络栈不同（ConnectError / ProxyError 等），只断言"按类型归类"
    assert result.errors and sum(result.errors.values()) == 2


def test_main_stub_success_writes_json(capsys, tmp_path):
    load = _load()
    out = tmp_path / "load.json"
    code = load.main(["--stub", "--requests", "6", "--concurrency", "2", "--json-out", str(out)])
    assert code == 0
    printed = capsys.readouterr().out
    assert "QPS" in printed and "本地桩" in printed
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["total"] == 6
    assert data["success"] == 6
    assert {"p50_ms", "p95_ms", "p99_ms"} <= set(data)


def test_main_stub_failure_returns_nonzero(capsys):
    load = _load()
    code = load.main(
        ["--stub", "--requests", "4", "--concurrency", "1", "--stub-fail-every", "2"]
    )
    assert code == 1
    printed = capsys.readouterr().out
    assert "失败分布" in printed


def test_main_requires_token_for_real_link(capsys):
    load = _load()
    assert load.main(["--requests", "1"]) == 2
    assert "BLOCKED" in capsys.readouterr().out


def test_main_rejects_invalid_counts(capsys):
    load = _load()
    assert load.main(["--requests", "0"]) == 2
    assert load.main(["--concurrency", "0"]) == 2
    assert "BLOCKED" in capsys.readouterr().out


def test_main_mints_token_and_uses_custom_path(monkeypatch):
    load = _load()
    fake_module = types.ModuleType("app.core.llm_token")
    fake_module.create_agent_llm_token = lambda task_id, agent_id, ttl: "minted-token"
    monkeypatch.setitem(sys.modules, "app.core.llm_token", fake_module)

    captured: dict = {}

    async def _fake_run(url, payload, total, concurrency, headers=None, timeout=60.0):
        captured.update(url=url, headers=headers, total=total, concurrency=concurrency)
        result = load.LoadResult(total=total, success=total, elapsed=1.0)
        result.latencies = [0.01] * total
        return result

    monkeypatch.setattr(load, "run_load", _fake_run)
    code = load.main(
        ["--mint-token", "--requests", "2", "--concurrency", "1", "--path", "/custom"]
    )
    assert code == 0
    assert captured["url"] == "http://127.0.0.1:8010/custom"
    assert captured["headers"] == {"X-Agent-Task-Token": "minted-token"}
    assert captured["total"] == 2 and captured["concurrency"] == 1


def test_main_accepts_explicit_token(monkeypatch):
    load = _load()
    captured: dict = {}

    async def _fake_run(url, payload, total, concurrency, headers=None, timeout=60.0):
        captured.update(url=url, headers=headers)
        result = load.LoadResult(total=total, success=total, elapsed=2.0)
        result.latencies = [0.01] * total
        return result

    monkeypatch.setattr(load, "run_load", _fake_run)
    code = load.main(
        ["--token", "given", "--base-url", "http://backend:9000/", "--requests", "1"]
    )
    assert code == 0
    assert captured["url"] == "http://backend:9000/api/v1/llm/chat"
    assert captured["headers"] == {"X-Agent-Task-Token": "given"}


def test_script_module_is_importable_from_backend_root():
    """脚本按 `python scripts/x.py` 从 backend 运行，必须能定位同仓库的 app 包。"""
    load = _load()
    assert (Path(load.BACKEND_ROOT) / "app").is_dir()
