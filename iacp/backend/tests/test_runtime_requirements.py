"""运行期依赖契约：缺依赖不再静默换实现。

对应 §"执行面组合爆炸"：LangGraph / aiokafka / AutoGen / CrewAI 任何一项
装不上，历史上都会自动改用另一种实现继续跑。这些"等价路径"只在注释里等价，
没有任何测试能证明两条实现语义一致；演示机最可能的状态恰恰是"只装了基础
依赖"，于是走的就是覆盖最少的那条分支。

现在的约定：

- 配置选中某后端 → 缺依赖 = 启动期 ``RuntimeError``，报错写清缺什么、谁触发；
- 想不装 → 显式关掉（``PRO_LANGGRAPH_ENABLED=false`` / ``EVENT_BUS=redis``）；
- 配置写错（``EVENT_BUS=raft``）→ 报错，不再被当成 redis。
"""
from __future__ import annotations

import pytest

from app.config import settings
from app.core import runtime_requirements as rr
from app.pro import bus, graph


def test_default_configuration_requires_langgraph_and_langchain():
    reqs = rr.active_requirements()
    assert [r.module for r in reqs] == ["langgraph", "langchain_openai"]


def test_explicit_off_drops_requirement(monkeypatch):
    monkeypatch.setattr(settings, "pro_langgraph_enabled", False)
    monkeypatch.setattr(settings, "pro_langchain_enabled", False)
    assert rr.active_requirements() == []


def test_langchain_required_only_when_enabled(monkeypatch):
    """PRO_LANGCHAIN_ENABLED=true 时缺 langchain-openai 是启动失败，不是静默回落原版 SDK。"""
    monkeypatch.setattr(settings, "pro_langchain_enabled", True)
    modules = [r.module for r in rr.active_requirements()]
    assert "langchain_openai" in modules
    monkeypatch.setattr(settings, "pro_langchain_enabled", False)
    modules = [r.module for r in rr.active_requirements()]
    assert "langchain_openai" not in modules


def test_kafka_selected_by_switch(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "kafka")
    assert "aiokafka" in [r.module for r in rr.active_requirements()]


def test_kafka_selected_by_bootstrap_servers_under_auto(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "auto")
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "127.0.0.1:9092")
    assert "aiokafka" in [r.module for r in rr.active_requirements()]


def test_redis_bus_does_not_require_kafka(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "redis")
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "127.0.0.1:9092")
    assert "aiokafka" not in [r.module for r in rr.active_requirements()]


def test_autogen_and_crewai_are_required_only_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(settings, "pro_crewai_enabled", True)
    modules = [r.module for r in rr.active_requirements()]
    assert "autogen_agentchat" in modules and "crewai" in modules


def test_missing_requirements_reports_unimportable(monkeypatch):
    monkeypatch.setattr(rr, "_importable", lambda name: name != "langgraph")
    assert [r.module for r in rr.missing_requirements()] == ["langgraph"]


def test_assert_runtime_ready_raises_with_actionable_message(monkeypatch):
    monkeypatch.setattr(rr, "_importable", lambda name: False)
    with pytest.raises(RuntimeError) as exc:
        rr.assert_runtime_ready()
    message = str(exc.value)
    assert "langgraph" in message
    assert "PRO_LANGGRAPH_ENABLED" in message
    assert "缺依赖就用等价实现" in message


def test_assert_runtime_ready_passes_when_installed(monkeypatch):
    monkeypatch.setattr(rr, "_importable", lambda name: True)
    rr.assert_runtime_ready()  # 不抛


def test_describe_backends_lists_every_execution_surface(monkeypatch):
    monkeypatch.setattr(settings, "pro_langgraph_enabled", True)
    monkeypatch.setattr(settings, "event_bus", "redis")
    info = rr.describe_backends()
    assert info["graph"] == "langgraph"
    assert info["bus"] == "redis"
    assert set(info) == {"graph", "bus", "autogen", "crewai", "neo4j"}


# ── 选路函数：装不上就报错，不再返回"另一种实现" ──────────────────────


def test_graph_backend_raises_when_langgraph_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "pro_langgraph_enabled", True)
    monkeypatch.setattr(graph, "langgraph_available", lambda: False)
    with pytest.raises(RuntimeError) as exc:
        graph.graph_backend()
    assert "PRO_LANGGRAPH_ENABLED=false" in str(exc.value)


def test_graph_backend_builtin_only_when_explicitly_disabled(monkeypatch):
    monkeypatch.setattr(settings, "pro_langgraph_enabled", False)
    assert graph.graph_backend() == "builtin-loop"


def test_graph_backend_langgraph_when_available(monkeypatch):
    monkeypatch.setattr(settings, "pro_langgraph_enabled", True)
    monkeypatch.setattr(graph, "langgraph_available", lambda: True)
    assert graph.graph_backend() == "langgraph"


def test_bus_mode_kafka_requires_aiokafka(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "kafka")
    monkeypatch.setattr(bus, "_kafka_importable", lambda: False)
    with pytest.raises(RuntimeError) as exc:
        bus.bus_mode()
    assert "aiokafka" in str(exc.value) and "EVENT_BUS=redis" in str(exc.value)


def test_bus_mode_auto_without_address_is_redis(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "auto")
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "")
    assert bus.bus_mode() == "redis"


def test_bus_mode_auto_with_address_requires_aiokafka(monkeypatch):
    monkeypatch.setattr(settings, "event_bus", "auto")
    monkeypatch.setattr(settings, "kafka_bootstrap_servers", "127.0.0.1:9092")
    monkeypatch.setattr(bus, "_kafka_importable", lambda: False)
    with pytest.raises(RuntimeError):
        bus.bus_mode()


def test_bus_mode_rejects_unknown_value(monkeypatch):
    """写错的 EVENT_BUS 曾经被当成 redis，静默跑到另一套队列语义上。"""
    monkeypatch.setattr(settings, "event_bus", "raft")
    with pytest.raises(RuntimeError) as exc:
        bus.bus_mode()
    assert "EVENT_BUS='raft'" in str(exc.value)


def test_worker_entrypoint_applies_runtime_contract(monkeypatch):
    """Worker 进程启动同样执行依赖契约：缺依赖立即报错退出，不等第一单任务。"""
    import asyncio

    from app.workers import common

    monkeypatch.setattr(rr, "_importable", lambda name: False)

    async def _noop(stop):
        return None

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(common.run_worker("contract-check", _noop))
    assert "缺依赖就用等价实现" in str(exc.value)
