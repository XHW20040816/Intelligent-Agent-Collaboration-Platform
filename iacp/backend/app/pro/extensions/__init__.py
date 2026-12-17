"""Pro 三项扩展：Neo4j 只读图投影、AutoGen 规划审查、CrewAI 文档流水线。

已按职责拆成子模块；包本身只做惰性代理：
- `包.名字` 实时转发到拥有它的子模块（不是副本）；
- 对 `包.名字` 打桩会写进该子模块，两种打桩方向都生效；
- `from 包 import 名字` 与拆分前用法一致。
"""
from __future__ import annotations

import sys as _sys
import types as _types

from . import (
    documents,  # noqa: F401
    neo4j,  # noqa: F401
    prompts,  # noqa: F401
    review,  # noqa: F401
)

# ── 兼容层：名字实时解析 + 打桩转发（理由见本文件顶部） ────────────────
_OWNERS = {
    "DIMENSION_LABELS": "prompts",
    "PLAN_QUALITY_RUBRIC": "prompts",
    "_AUTOGEN_PLANNER": "prompts",
    "_AUTOGEN_REVIEWER": "prompts",
    "_NEG_VERDICT_EN": "prompts",
    "_NEG_VERDICT_ZH": "prompts",
    "_autogen_model_client": "review",
    "_autogen_termination": "review",
    "_crewai_llm": "documents",
    "_extract_json_block": "review",
    "_generate_document_with_crewai_sync": "documents",
    "_get_driver": "neo4j",
    "_is_negative_verdict": "review",
    "_is_positive_verdict": "review",
    "_neo4j_driver": "neo4j",
    "_plan_with_autogen": "review",
    "_review_accepted": "review",
    "_review_verdict": "review",
    "_slug": "documents",
    "_transcript_from_autogen_messages": "review",
    "_usage_from_autogen_messages": "review",
    "autogen_available": "review",
    "close_neo4j": "neo4j",
    "crewai_available": "documents",
    "file_impact": "neo4j",
    "generate_document": "documents",
    "graph_context_for_concepts": "neo4j",
    "neo4j_available": "neo4j",
    "plan_with_review": "review",
    "project_concepts": "neo4j",
    "rebuild_graph_projection": "neo4j",
    "related_concepts": "neo4j",
    "review_failure": "review",
    "sync_ontology_event": "neo4j",
    "sync_task_event": "neo4j",
    "task_graph": "neo4j",
    "trace_concept": "neo4j",
}


def _children():
    prefix = "app.pro.extensions."
    out = []
    for part in ("prompts", "neo4j", "documents", "review"):
        module = _sys.modules.get(prefix + part)
        if module is not None:
            out.append(module)
    return out


def _owner_of(name: str):
    """名字的归属模块：先查归属表，再退回"哪个子模块导入过它"。

    拆分前 `app.core.sandbox.shutil` / `.container` 这类模块级导入也能被访问和
    打桩，退回逻辑保证这种用法继续有效（同名对象在所有子模块里是同一个）。
    """
    owner = _OWNERS.get(name)
    if owner:
        return _sys.modules.get("app.pro.extensions." + owner)
    for module in _children():
        if hasattr(module, name):
            return module
    return None


class _FacadeModule(_types.ModuleType):
    """包命名空间不存副本：读走子模块，写也写子模块。"""

    def __getattr__(self, name: str):
        module = _owner_of(name)
        if module is not None:
            return getattr(module, name)
        raise AttributeError("module app.pro.extensions has no attribute " + repr(name))

    def __setattr__(self, name: str, value) -> None:
        module = _owner_of(name)
        if module is not None:
            setattr(module, name, value)
            return
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _FacadeModule
