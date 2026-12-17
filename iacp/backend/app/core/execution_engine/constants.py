"""`execution_engine` 的 constants 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio
import os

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
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)
from app.core.paths import projects_root

ORCHESTRATOR_ID = "orchestrator-01"


# 下发给 Agent 的上游产物总预算（字符）。与技能注入预算一起，保证单次调用的
# prompt 规模可控；模型上下文更大时可调高。
#
# 默认值从 8000 提到 20000：8000 只够放 3~4 个中等文件，写项目级代码时下游几乎
# 看不到上游实现，只能靠猜接口。放不下时不会截断代码，而是退化为签名摘要，
# 所以调大不会失控；觉得费 token 可以调回。

# RAG 证据入库的超时（秒）。首次入库要加载 sentence-transformers 模型：
# 实测 import torch 约 15s + 从磁盘加载约 9s（模型没缓存时还要下载数百 MB），
# 离线/慢网环境可能几分钟。它是后置副作用，绝不能让任务推进等它。
EVIDENCE_INDEX_TIMEOUT_SECONDS = float(
    os.environ.get("RAG_INDEX_TIMEOUT_SECONDS", "60")
)


PROJECTS_DIR = projects_root()


# Agent 回包上限：恶意 Agent 可返回超大 JSON 打爆 worker 内存。
# 8MB 足够正常产物（信封里的技能文本已另走落库省略），超限直接判失败。
_MAX_AGENT_RESPONSE_BYTES = 8 * 1024 * 1024

# 后台证据入库任务集合：只做旁路清理，任务推进不等它。
_evidence_tasks: set[asyncio.Task] = set()
