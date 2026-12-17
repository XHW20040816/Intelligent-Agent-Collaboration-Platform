"""群内协商协议：发言、认领、共识与授标。

已按职责拆成子模块；包本身只做惰性代理：
- `包.名字` 实时转发到拥有它的子模块（不是副本）；
- 对 `包.名字` 打桩会写进该子模块，两种打桩方向都生效；
- `from 包 import 名字` 与拆分前用法一致。
"""
from __future__ import annotations

import sys as _sys
import types as _types

from . import (
    assignment,  # noqa: F401
    negotiate,  # noqa: F401
    protocol,  # noqa: F401
    session,  # noqa: F401
    types,  # noqa: F401
)

# ── 兼容层：名字实时解析 + 打桩转发（理由见本文件顶部） ────────────────
_OWNERS = {
    "ACTIONS": "protocol",
    "Assignment": "assignment",
    "Claim": "protocol",
    "GroupSpeakUnsupported": "types",
    "LevelResult": "types",
    "MAX_REASON_CHARS": "protocol",
    "MAX_TEXT_CHARS": "protocol",
    "PROTOCOL": "protocol",
    "TRANSCRIPT_CHARS": "protocol",
    "Utterance": "protocol",
    "_ACTION_ALIASES": "protocol",
    "_MAX_SPEAK_RESPONSE_BYTES": "protocol",
    "_NegotiationInterrupted": "types",
    "_add_message": "session",
    "_agent_task_token": "session",
    "_agent_type_of": "session",
    "_bind_subtask": "negotiate",
    "_claim_rank": "assignment",
    "_confidence_of": "protocol",
    "_fallback_level": "negotiate",
    "_load_meta": "session",
    "_node_cards": "session",
    "_phases_for": "negotiate",
    "_proxy_tokens": "session",
    "_speak_payload": "session",
    "_utcnow": "session",
    "apply_utterance": "protocol",
    "build_transcript": "assignment",
    "choose_members": "assignment",
    "close_task_group": "negotiate",
    "consensus_of": "assignment",
    "draft_assignment": "assignment",
    "ensure_group": "session",
    "negotiate_level": "negotiate",
    "normalize_action": "protocol",
    "parse_speak": "protocol",
    "request_help": "negotiate",
    "speak_to_agent": "session",
}


def _children():
    prefix = "app.core.group_negotiation."
    out = []
    for part in ("types", "protocol", "assignment", "session", "negotiate"):
        module = _sys.modules.get(prefix + part)
        if module is not None:
            out.append(module)
    return out


def _reader(name: str):
    """读方向的归属模块：先查归属表，再退回"哪个子模块导入过它"。"""
    owner = _OWNERS.get(name)
    if owner:
        return _sys.modules.get("app.core.group_negotiation." + owner)
    for module in _children():
        if hasattr(module, name):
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
        module = _sys.modules.get("app.core.group_negotiation." + owner)
        return [module] if module is not None else []
    return [module for module in _children() if hasattr(module, name)]


class _FacadeModule(_types.ModuleType):
    """包命名空间不存副本：读走子模块，写也写子模块。"""

    def __getattr__(self, name: str):
        module = _reader(name)
        if module is not None:
            return getattr(module, name)
        raise AttributeError("module app.core.group_negotiation has no attribute " + repr(name))

    def __setattr__(self, name: str, value) -> None:
        targets = _writers(name)
        if targets:
            for module in targets:
                setattr(module, name, value)
            return
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _FacadeModule
