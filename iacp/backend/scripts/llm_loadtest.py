"""LLM 全链路压测：Agent 任务令牌 → 后端代理 → 模型配置，输出 QPS / P50 / P95 / 失败率。

两种模式，**口径必须区分清楚**：

- 真实链路（默认）：对运行中的后端 ``POST /api/v1/llm/chat``，请求带 Agent 任务令牌，
  由后端解密已注册的模型配置并完成一次模型调用。测的是"平台代理层 + 真实模型"，
  结果受厂商限流、网络与模型生成速度影响，属于端到端时延。
- 本地桩（``--stub``）：脚本内起一个线程级 HTTP 桩，按 ``--stub-delay-ms`` 固定延时
  返回 ``{"content": ...}``。**只测压测脚本与传输链路本身**，不代表模型时延，
  用于没有模型密钥的环境下验证压测流程与报告口径。

令牌获取：
- ``--token`` 直接给已有的任务令牌；
- ``--mint-token`` 用本机 JWT 密钥签发（需与后端共用同一套密钥环）。

用法（backend 目录下）::

    $env:PYTHONIOENCODING = "utf-8"
    # 1) 无模型环境：先验证压测流程
    .\\venv\\Scripts\\python.exe scripts\\llm_loadtest.py --stub --requests 200 --concurrency 8
    # 2) 真实链路
    .\\venv\\Scripts\\python.exe scripts\\llm_loadtest.py --mint-token --task-id <task> ^
        --agent-id <agent> --requests 100 --concurrency 4

注意：后端对每个 Agent 有 ``AGENT_LLM_PROXY_MAX_REQUESTS_PER_MINUTE`` 限流，
高并发下 429 是**被限流**而不是链路故障；压测前应按目标并发调整该配置。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import httpx  # noqa: E402

DEFAULT_PATH = "/api/v1/llm/chat"
DEFAULT_MESSAGE = "请用一句话说明什么是分布式任务编排。"


def percentile(values: Iterable[float], pct: float) -> float:
    """线性插值百分位（与 numpy 默认口径一致），入参需已排序。"""
    data = list(values)
    if not data:
        return float("nan")
    k = (len(data) - 1) * pct / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return data[int(k)]
    return data[lo] * (hi - k) + data[hi] * (k - lo)


@dataclass
class LoadResult:
    """一次压测的原始结果与派生指标。"""

    total: int = 0
    success: int = 0
    failure: int = 0
    latencies: list[float] = field(default_factory=list)
    errors: dict[str, int] = field(default_factory=dict)
    elapsed: float = 0.0

    @property
    def failure_rate(self) -> float:
        return (self.failure / self.total) if self.total else 0.0

    @property
    def qps(self) -> float:
        return (self.total / self.elapsed) if self.elapsed > 0 else 0.0

    def summary(self) -> dict:
        ordered = sorted(self.latencies)
        return {
            "total": self.total,
            "success": self.success,
            "failure": self.failure,
            "failure_rate": round(self.failure_rate, 4),
            "elapsed_s": round(self.elapsed, 3),
            "qps": round(self.qps, 2),
            "p50_ms": round(percentile(ordered, 50) * 1000, 2),
            "p95_ms": round(percentile(ordered, 95) * 1000, 2),
            "p99_ms": round(percentile(ordered, 99) * 1000, 2),
            "max_ms": round((ordered[-1] if ordered else float("nan")) * 1000, 2),
            "errors": dict(self.errors),
        }


def build_payload(message: str) -> dict:
    """后端代理的简化协议请求体。"""
    return {"messages": [{"role": "user", "content": message}], "temperature": 0.3}


async def run_load(
    url: str,
    payload: dict,
    total: int,
    concurrency: int,
    headers: dict | None = None,
    timeout: float = 60.0,
) -> LoadResult:
    """并发打点：返回成功/失败计数与每次成功请求的时延。

    失败判定包含传输异常与非 200 响应；"200 但响应体缺 content"同样算失败——
    代理把上游错误包装成 200 的情况如果不算失败，失败率会被系统性低估。
    """
    result = LoadResult(total=total)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async with httpx.AsyncClient(timeout=timeout) as client:

        async def _one() -> bool:
            async with semaphore:
                started = time.perf_counter()
                try:
                    response = await client.post(url, json=payload, headers=headers or {})
                except Exception as exc:  # noqa: BLE001 - 任何传输异常都计为失败
                    result.errors[type(exc).__name__] = (
                        result.errors.get(type(exc).__name__, 0) + 1
                    )
                    return False
                latency = time.perf_counter() - started
                if response.status_code != 200:
                    key = f"http_{response.status_code}"
                    result.errors[key] = result.errors.get(key, 0) + 1
                    return False
                try:
                    body = response.json()
                except ValueError:
                    result.errors["invalid_json"] = result.errors.get("invalid_json", 0) + 1
                    return False
                if not isinstance(body, dict) or "content" not in body:
                    result.errors["missing_content"] = (
                        result.errors.get("missing_content", 0) + 1
                    )
                    return False
                result.latencies.append(latency)
                return True

        started = time.perf_counter()
        outcomes = await asyncio.gather(*(_one() for _ in range(total)))
        result.elapsed = time.perf_counter() - started

    result.success = sum(1 for ok in outcomes if ok)
    result.failure = total - result.success
    return result


def make_stub_handler(delay_ms: float = 20.0, fail_every: int = 0):
    """构造本地桩的请求处理器：固定延时 + 可选周期性 5xx。"""
    counter = {"n": 0, "lock": threading.Lock()}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server 约定的方法名
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            with counter["lock"]:
                counter["n"] += 1
                index = counter["n"]
            if fail_every and index % fail_every == 0:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"detail": "stub failure"}')
                return
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            body = json.dumps({"content": "stub-ok", "model": "stub"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # 静音：压测时不要把每个请求打到 stdout
            return

    return _Handler


def start_stub(delay_ms: float = 20.0, fail_every: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """起本地桩服务（后台线程），返回 (server, base_url)。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_stub_handler(delay_ms, fail_every))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def mint_token(task_id: str, agent_id: str, ttl: int = 600) -> str:
    """用本机 JWT 密钥签发 Agent 任务令牌（需与后端共用密钥环）。"""
    from app.core.llm_token import create_agent_llm_token

    return create_agent_llm_token(task_id, agent_id, ttl)


def _print_summary(summary: dict, mode: str) -> None:
    print(f"模式: {mode}")
    print(f"请求数: {summary['total']}  成功: {summary['success']}  失败: {summary['failure']}"
          f"  失败率: {summary['failure_rate'] * 100:.2f}%")
    print(f"总耗时: {summary['elapsed_s']}s  QPS: {summary['qps']}")
    print(f"时延(ms): p50={summary['p50_ms']}  p95={summary['p95_ms']}"
          f"  p99={summary['p99_ms']}  max={summary['max_ms']}")
    if summary["errors"]:
        print("失败分布: " + ", ".join(f"{k}={v}" for k, v in sorted(summary["errors"].items())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM 全链路压测（QPS / P50 / P95 / 失败率）")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010", help="后端地址")
    parser.add_argument("--path", default=DEFAULT_PATH, help="压测路径")
    parser.add_argument("--requests", type=int, default=200, help="总请求数")
    parser.add_argument("--concurrency", type=int, default=8, help="并发数")
    parser.add_argument("--timeout", type=float, default=60.0, help="单请求超时（秒）")
    parser.add_argument("--max-failure-rate", type=float, default=0.0,
                        help="允许的失败率上限，超过则退出码 1")
    parser.add_argument("--token", default="", help="已有的 Agent 任务令牌")
    parser.add_argument("--mint-token", action="store_true", help="用本机密钥签发令牌")
    parser.add_argument("--task-id", default="loadtest-task", help="签发令牌用的任务 ID")
    parser.add_argument("--agent-id", default="loadtest-agent", help="签发令牌用的 Agent ID")
    parser.add_argument("--ttl", type=int, default=600, help="签发令牌有效期（秒）")
    parser.add_argument("--message", default=DEFAULT_MESSAGE, help="发送给模型的用户消息")
    parser.add_argument("--stub", action="store_true", help="使用本地桩（只测传输链路）")
    parser.add_argument("--stub-delay-ms", type=float, default=20.0, help="桩的固定延时")
    parser.add_argument("--stub-fail-every", type=int, default=0, help="桩每 N 次返回 503")
    parser.add_argument("--json-out", default="", help="把结果写入 JSON 文件")
    args = parser.parse_args(argv)

    if args.requests <= 0 or args.concurrency <= 0:
        print("BLOCKED: --requests / --concurrency 必须为正整数")
        return 2

    server = None
    if args.stub:
        server, base_url = start_stub(args.stub_delay_ms, args.stub_fail_every)
        mode = f"本地桩（仅传输链路，不代表模型时延；桩延时 {args.stub_delay_ms}ms）"
        headers: dict[str, str] = {}
        url = f"{base_url}{args.path}"
    else:
        token = args.token
        if not token and args.mint_token:
            token = mint_token(args.task_id, args.agent_id, args.ttl)
        if not token:
            print("BLOCKED: 真实链路需要 --token 或 --mint-token")
            return 2
        mode = "真实链路（后端代理 → 已注册模型）"
        headers = {"X-Agent-Task-Token": token}
        url = f"{args.base_url.rstrip('/')}{args.path}"

    try:
        result = asyncio.run(
            run_load(
                url,
                build_payload(args.message),
                args.requests,
                args.concurrency,
                headers=headers,
                timeout=args.timeout,
            )
        )
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    summary = result.summary()
    _print_summary(summary, mode)
    if args.json_out:
        payload = {"mode": mode, "target": url, **summary}
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"结果已写入 {args.json_out}")

    if result.failure_rate > args.max_failure_rate:
        print(
            f"FAILED: 失败率 {result.failure_rate * 100:.2f}% 超过上限 "
            f"{args.max_failure_rate * 100:.2f}%"
        )
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
