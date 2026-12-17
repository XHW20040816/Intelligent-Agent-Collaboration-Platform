"""`execution_engine` 的 agent_stream 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import json
import time

import httpx

from app.core.agent_prompts import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_PROMPTS,
    build_agent_prompt,
    render_prompt,
)
from app.core.context_builder import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_CONTEXT_MAX_CHARS,
    _build_context,
)
from app.core.execution_project_io import (  # noqa: F401 — 项目产物落盘定义已下沉，保留历史导入面
    _collect_planned,
    _finalize_project,
    _flush_subtask_output,
    _node_label,
    _persist_planned,
    _save_code_to_project,
    _settle_aborted_project,
    _status_message,
)
from app.core.observability import log_swallowed
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)
from app.core.redis_client import (
    check_cancellation,
    touch_task_heartbeat,
)
from app.core.self_healing import (
    TaskCancelledError,
)

from . import constants


async def _read_response_json(resp: httpx.Response) -> dict:
    """按字节上限读取响应体，避免恶意 Agent 的无上限 JSON 耗尽内存。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > constants._MAX_AGENT_RESPONSE_BYTES:
            raise ValueError(
                f"Agent 响应超过 {constants._MAX_AGENT_RESPONSE_BYTES // (1024 * 1024)}MB，已拒绝"
            )
        chunks.append(chunk)
    return json.loads(b"".join(chunks).decode("utf-8"))


async def _run_with_cancel(coro, task_id: str, poll_interval: float = 2.0):
    """执行协程并轮询取消信号；取消时中断协程（含正在进行的 Agent HTTP 调用）。

    同时负责续期任务执行心跳：子任务可能连续跑几分钟（Agent/LLM 调用），
    期间没有其它地方写心跳，若不在这里续期会被看门狗误判为孤儿任务。
    """
    waiter = asyncio.create_task(coro)
    last_heartbeat = 0.0
    try:
        while True:
            now = time.monotonic()
            if now - last_heartbeat >= 30:
                await touch_task_heartbeat(task_id)
                last_heartbeat = now
            done, _ = await asyncio.wait({waiter}, timeout=poll_interval)
            if waiter in done:
                return waiter.result()
            if await check_cancellation(task_id):
                waiter.cancel()
                try:
                    await waiter
                except BaseException as exc:
                    log_swallowed(__name__, "_run_with_cancel", exc, level="debug")
                raise TaskCancelledError(f"任务 {task_id} 已被取消")
    finally:
        if not waiter.done():
            waiter.cancel()
            try:
                await waiter
            except BaseException as exc:
                log_swallowed(__name__, "_run_with_cancel", exc, level="debug")


async def stream_via_agent(
    client: "httpx.AsyncClient",
    endpoint: str,
    headers: dict,
    envelope: dict,
    *,
    task_id: str = "",
    subtask_id: str = "",
) -> dict | None:
    """流式调用 Agent 的 /task/stream（SSE），边收增量边转发到 WS。

    - 端点不存在（404/405，旧版 Agent）→ 返回 None，调用方回退普通 /task；
    - 收到 result 事件 → 返回完整 INFORM 信封（与 /task 返回体一致）；
    - 收到 error 事件 → 返回 REJECT 信封，交给调用方做与 /task 相同的信封解析；
    - 其他 HTTP 错误 → 抛异常，由调用方按 Agent 不可用路径处理。
    delta 增量经 Redis 发布到 iacp:subtask:stream，供 WS 订阅者实时展示；
    增量只用于前端进度展示，不参与结果判定。
    """
    from app.core.redis_client import publish_subtask_stream

    url = endpoint.rstrip("/") + "/task/stream"
    # 流式响应同样要设上限：恶意/异常 Agent 可以持续发 data: 行而不发空行，
    # data_lines 会无限增长直至打爆 worker 内存；即使正常分事件，无限 delta
    # 也会把 Redis 发布通道刷满。口径与 /task 回包一致（8MB）。
    streamed_bytes = 0
    async with client.stream("POST", url, json=envelope, headers=headers) as resp:
        if resp.status_code in (404, 405):
            return None
        resp.raise_for_status()
        event = ""
        data_lines: list[str] = []
        async for line in resp.aiter_lines():
            streamed_bytes += len(line) + 1
            if streamed_bytes > constants._MAX_AGENT_RESPONSE_BYTES:
                raise ValueError(
                    f"Agent 流式响应超过 "
                    f"{constants._MAX_AGENT_RESPONSE_BYTES // (1024 * 1024)}MB，已中止"
                )
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
            elif not line.strip():
                # 空行 = SSE 事件结束
                if data_lines:
                    payload = "".join(data_lines)
                    if event == "delta":
                        try:
                            text = json.loads(payload).get("text", "")
                        except Exception:
                            text = payload
                        if text:
                            await publish_subtask_stream(task_id, subtask_id, text)
                    elif event in ("result", "error"):
                        return json.loads(payload)
                event, data_lines = "", []
        return None


class _AgentUnavailableError(Exception):
    """智能体不可达异常，触发重试或 LLM 兜底。"""
    pass
