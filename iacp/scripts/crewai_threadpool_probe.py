"""验证 Doc Agent 的 CrewAI 专用线程池在默认执行器关闭后仍可调度。

复现集群偶发失败：uvicorn/anyio 关停路径会 ``shutdown_default_executor()``，
若 CrewAI 同步流水线走 ``asyncio.to_thread``，后续请求会抛
``RuntimeError: cannot schedule new futures after shutdown``，表现为 Agent
返回 REJECT、CrewAI 只跑 3 个阶段。本探针主动关闭当前事件循环的默认执行器，
再调用 ``_maybe_crewai_document``，断言它仍能通过 ``_CREW_EXECUTOR`` 完成
两次调度（第二次用于确认线程池可复用）。

用法（backend venv 或 agents venv 均可）::

    backend\\venv\\Scripts\\python.exe iacp\\scripts\\crewai_threadpool_probe.py
"""
from __future__ import annotations

import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED_DIR = os.path.join(HERE, "..", "agents", "shared")
sys.path.insert(0, os.path.abspath(SHARED_DIR))

import agent_server as srv  # noqa: E402

CALLS = {"n": 0}


def _fake_raw(description, task_context, context, override_config, proxy):
    CALLS["n"] += 1
    return f"probe-output-{CALLS['n']}"


async def main() -> int:
    srv._crewai_document_raw = _fake_raw  # type: ignore[assignment]
    envelope = srv.IoAEnvelope(
        msg_id="probe-msg",
        session_id="probe-session",
        sender_id="orchestrator-01",
        receiver_id="doc-agent-01",
        performative="REQUEST",
        content={
            "runtime_profile": "pro",
            "pro_crewai_enabled": True,
            "description": "线程池关闭后的调度探针",
            "task_context": "验证专用线程池不受默认执行器关闭影响",
            "context": "",
        },
        timestamp="2026-12-07T00:00:00+00:00",
    )

    loop = asyncio.get_running_loop()
    # 模拟 uvicorn/anyio 关停路径：先创建并关闭默认执行器。
    await loop.run_in_executor(None, lambda: None)
    assert loop._default_executor is not None  # type: ignore[attr-defined]
    loop._default_executor.shutdown(wait=True)  # type: ignore[attr-defined]

    first = await srv._maybe_crewai_document(envelope, "doc_agent")
    second = await srv._maybe_crewai_document(envelope, "doc_agent")

    ok = first == "probe-output-1" and second == "probe-output-2" and CALLS["n"] == 2
    print(f"{'PASS' if ok else 'FAIL'} crewai-dedicated-executor calls={CALLS['n']} first={first!r} second={second!r}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
