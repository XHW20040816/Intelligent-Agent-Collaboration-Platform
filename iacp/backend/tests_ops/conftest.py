"""独立包（``iacp/agents`` 与 ``backend/scripts``）的测试夹具。

这两个包不并入 ``--cov=app``：``agents`` 是独立镜像（``iacp/agents/Dockerfile``，
``iacp-agents``）部署的智能体进程，``scripts`` 是运维/CI 入口。它们放在单独的
测试目录、单独的覆盖率命令里统计，避免"未覆盖的运维代码"把后端 app 的
100% 口径稀释成 90% 上下——两套代码的"应当被覆盖到什么程度"本就不同。

本目录刻意不依赖数据库 / Redis / 外部模型 / 外部命令：所有 IO 边界（DB 会话、
HTTP 客户端、subprocess、SMTP、ChromaDB）都在用例里打桩，因此可以在没有任何
service 容器的情况下单独跑，CI 里也不额外起服务。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
AGENTS_DIR = BACKEND_DIR.parent / "agents"

# 独立部署包与后端是两个 rootdir：脚本按 `python scripts/x.py` 从 backend 运行，
# 智能体按 `python code_agent/main.py` 从 agents 运行。测试同时需要两者的导入根。
for _path in (str(AGENTS_DIR), str(BACKEND_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


@pytest.fixture(autouse=True)
def _reset_agent_state(monkeypatch):
    """清掉 agent_server 的进程级单例与在跑任务表，避免用例互相污染。

    这些是模块级全局（LLM client 缓存、专属令牌、/task 任务表），
    生产上只在一个 Agent 进程里活一次，测试里必须逐用例复位。
    """
    from shared import agent_server

    agent_server._active_task_runs.clear()
    agent_server._cancel_events.clear()
    agent_server._openai_client_cache.clear()
    agent_server.set_self_token("")
    monkeypatch.setattr(agent_server, "_llm_client", None)
    monkeypatch.setattr(agent_server, "_llm_config", None)
    yield
    agent_server._active_task_runs.clear()
    agent_server._cancel_events.clear()
    agent_server._openai_client_cache.clear()
    agent_server.set_self_token("")
