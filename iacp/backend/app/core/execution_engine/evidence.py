"""`execution_engine` 的 evidence 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio

from loguru import logger

from app.core.agent_prompts import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_PROMPTS,
    build_agent_prompt,
    render_prompt,
)
from app.core.concurrency import evidence_slot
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
from app.core.knowledge_base import ingest_evidence
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)

from . import constants


def _schedule_evidence_index(
    agent_type: str,
    description: str,
    output: dict,
    task_id: str,
    owner_id: str,
    node_id: str = "",
) -> None:
    """把执行产物写 RAG 证据层放到后台执行，不阻塞任务推进。

    之前是 `await ingest_evidence(...)` 同步等待：模型冷启动时整个执行链停在
    子任务 completed 之后，任务状态一直是 running（心跳还在续期，看门狗也不会
    回收），前端看起来就是"卡死不走了"。改成后台任务 + 超时，索引慢/失败只记
    日志，任务照常推进到下一层。

    写入按 `task_id + node_id + 描述` 幂等（见 rag.evidence_doc_id），同一节点
    重跑只覆盖旧证据，不会在知识库留下重复条目。
    """

    async def _run() -> None:
        try:
            # 证据索引单独限流：同一层多个子任务同时完成时，若一起进 embedding
            # 编码会把 CPU/内存打满，反过来拖慢还在跑的节点。
            async with evidence_slot():
                await asyncio.wait_for(
                    ingest_evidence(
                        agent_type=agent_type,
                        description=description,
                        output=output,
                        task_id=task_id,
                        owner_id=owner_id,
                        node_id=node_id,
                    ),
                    timeout=constants.EVIDENCE_INDEX_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            logger.warning(
                f"[SubTask] RAG 证据索引超时（>{constants.EVIDENCE_INDEX_TIMEOUT_SECONDS:.0f}s），"
                f"已跳过（不影响任务状态）task={task_id[:8]}"
            )
        except Exception as exc:
            logger.warning(f"[SubTask] RAG 证据索引失败（不影响任务状态）: {exc}")

    task = asyncio.create_task(_run())
    constants._evidence_tasks.add(task)
    task.add_done_callback(constants._evidence_tasks.discard)
