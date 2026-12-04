"""项目上下文构建：把上游产物拼成下发 prompt 的项目感知上下文。

从 execution_engine 抽出（原文件 2500+ 行），独立测试、独立演进。
"""
from __future__ import annotations

import os

from loguru import logger

from app.core.code_index import build_project_context, normalize_rel_path
from app.models.task import SubTask

AGENT_CONTEXT_MAX_CHARS = int(os.environ.get("AGENT_CONTEXT_MAX_CHARS", "20000"))


def _build_context(
    subtask: SubTask,
    all_subtasks: dict,
    max_chars: int | None = None,
    existing: dict[str, str] | None = None,
    inventory: list[str] | None = None,
) -> str:
    """拼接上游产物作为本节点的上下文（项目感知）。

    与"按字符截断拼接"的旧实现相比，这里的差别在于：
    - 上游文件**整篇注入**，放不下才退化为**接口摘要**（类/函数签名），
      绝不注入半截函数——半截代码会让模型照着残缺接口猜，比不给更糟；
    - 显式告诉模型"本节点负责哪些文件、项目里还有哪些文件"，避免各写各的同名定义；
    - 优先级按相关性排：依赖清单 > 同包文件 > 根目录入口 > 其它。
    """
    budget = AGENT_CONTEXT_MAX_CHARS if max_chars is None else max_chars
    input_data = getattr(subtask, "input_data", None) or {}
    if not isinstance(input_data, dict):
        input_data = {}

    own_files = [
        rel
        for rel in (normalize_rel_path(f) for f in (input_data.get("files") or []) if isinstance(f, str))
        if rel
    ]
    project = input_data.get("project") if isinstance(input_data.get("project"), dict) else {}
    language = input_data.get("language") or project.get("language") or "python"
    agent_type = input_data.get("agent_type") or "code_agent"

    dep_files: dict[str, tuple[str, str]] = {}
    text_outputs: list[tuple[str, str]] = []

    for dep_id in subtask.dependencies or []:
        dep = all_subtasks.get(dep_id)
        if not dep or not dep.output_data:
            continue
        label = dep.description or str(dep_id)
        for key, value in dep.output_data.items():
            if key.startswith("_"):
                continue
            if key == "files" and isinstance(value, dict):
                for path, content in value.items():
                    if path.startswith("_") or not isinstance(content, str) or not content.strip():
                        continue
                    rel = normalize_rel_path(path)
                    if not rel:
                        logger.warning(f"[Context] 跳过非法上游路径: {path}")
                        continue
                    # 同一路径被多个上游产出时留后者（执行顺序即更新顺序）
                    dep_files[rel] = (content, label)
            elif isinstance(value, str) and len(value.strip()) > 20:
                text_outputs.append((f"{label} · {key}", value))

    # 规划清单 + 磁盘上已有文件（既说"这次要建什么"，也说"已经有什么"）
    file_tree = list(dict.fromkeys(project.get("file_tree") or []))

    return build_project_context(
        own_files=own_files,
        dep_files=dep_files,
        existing_files=existing or {},
        text_outputs=text_outputs,
        language=language,
        entry_points=project.get("entry_points") or [],
        file_tree=file_tree,
        existing_paths=inventory or [],
        agent_type=agent_type,
        budget=budget,
    )
