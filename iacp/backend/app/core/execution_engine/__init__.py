"""执行引擎（Flash 执行面）：按 DAG 分层调度子任务、调用 Agent、落盘产物、沙箱验证与自愈重试。

结构治理与拆分记录：
- 「产物落盘与最终化」已拆到 ``execution_project_io.py``（节点/任务产物汇总、路径安全
  落盘、冲突检测、编译验证定档、manifest 写入）。本包通过惰性代理重导出全部名字，
  历史导入路径 ``from app.core.execution_engine import _finalize_project`` 继续可用，
  且取到的是同一函数对象，不是包装副本。
- 本包按职责拆成六个子模块（逐行搬移，逻辑未改）：
  ``constants``（编排常量、项目根、Agent 回包上限）、
  ``evidence``（上下文装配/证据调度，旁路入库不阻塞主链）、
  ``failures``（失败定档、取消、闸门超时、子任务状态落库）、
  ``agent_stream``（Agent 调用与竞速：会话流、响应限长读取、取消竞争）、
  ``subtask``（子任务主流程与验证）、
  ``repair``（验证失败节点的自愈重跑）、
  ``lifecycle``（任务生命周期 execute_task 与层级团队协商）。
- 规模护栏与拆分边界由 ``tests/test_execution_engine_boundaries.py`` 守护；
  新增职责一律先落独立模块，不允许再堆回单文件。

包本身只做惰性代理：
- `包.名字` 实时转发到拥有它的子模块（不是副本）；
- 对 `包.名字` 打桩会写进该子模块，两种打桩方向都生效；
- `from 包 import 名字` 与拆分前用法一致。
"""
from __future__ import annotations

import sys as _sys
import types as _types

from . import (
    agent_stream,  # noqa: F401
    constants,  # noqa: F401
    evidence,  # noqa: F401
    failures,  # noqa: F401
    lifecycle,  # noqa: F401
    repair,  # noqa: F401
    subtask,  # noqa: F401
)

_PARTS = ("constants", "evidence", "failures", "agent_stream", "subtask", "repair", "lifecycle")
_PKG = "app.core.execution_engine"

# ── 兼容层：名字实时解析 + 打桩转发（理由见本文件顶部） ────────────────
_OWNERS = {
    "EVIDENCE_INDEX_TIMEOUT_SECONDS": "constants",
    "ORCHESTRATOR_ID": "constants",
    "PROJECTS_DIR": "constants",
    "_AgentUnavailableError": "agent_stream",
    "_MAX_AGENT_RESPONSE_BYTES": "constants",
    "_cancel_agent_task": "failures",
    "_evidence_tasks": "constants",
    "_execute_subtask": "subtask",
    "_execute_subtask_isolated": "subtask",
    "_fail_subtask_on_gate_timeout": "failures",
    "_fail_task": "failures",
    "_finish_subtask": "failures",
    "_negotiate_team_for_level": "lifecycle",
    "_notify_terminal": "failures",
    "_read_response_json": "agent_stream",
    "_record_message_sync": "subtask",
    "_repair_broken_nodes": "repair",
    "_run_with_cancel": "agent_stream",
    "_schedule_evidence_index": "evidence",
    "_set_subtask_state": "failures",
    "execute_task": "lifecycle",
    "stream_via_agent": "agent_stream",
}


def _reader(name: str):
    """读方向的归属模块：先查归属表，再退回"哪个子模块导入过它"。"""
    owner = _OWNERS.get(name)
    if owner:
        return _sys.modules.get(_PKG + "." + owner)
    for part in _PARTS:
        module = _sys.modules.get(_PKG + "." + part)
        if module is not None and hasattr(module, name):
            return module
    return None


def _writers(name: str) -> list:
    """写方向的模块集合。

    拆分前这些名字只存在于唯一的模块命名空间里，打一次桩就是全局生效。拆包后
    模块级导入（httpx / settings / _finalize_project ...）在每个子模块各有一份
    引用，只改一个子模块就会漏掉其它调用点，所以这里全部改。
    """
    owner = _OWNERS.get(name)
    if owner:
        module = _sys.modules.get(_PKG + "." + owner)
        return [module] if module is not None else []
    out = []
    for part in _PARTS:
        module = _sys.modules.get(_PKG + "." + part)
        if module is not None and hasattr(module, name):
            out.append(module)
    return out


class _FacadeModule(_types.ModuleType):
    """包命名空间不存副本：读走子模块，写也写子模块。"""

    def __getattr__(self, name: str):
        module = _reader(name)
        if module is not None:
            return getattr(module, name)
        raise AttributeError("module " + _PKG + " has no attribute " + repr(name))

    def __setattr__(self, name: str, value) -> None:
        targets = _writers(name)
        if targets:
            for module in targets:
                setattr(module, name, value)
            return
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _FacadeModule
