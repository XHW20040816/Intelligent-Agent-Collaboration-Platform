"""自愈修复：把验证失败的节点重跑一遍（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.models.task import SubTask

from . import subtask

# ─── 产物落盘：节点级增量提交 ────────────────────────────────────────
#
# 提交语义：若按"整任务成功才提交项目"——第三个节点挂掉时前两个节点的代码会一起丢，用户白跑十几分钟。
# 本项目采用**节点完成即落盘**，任务结束时再收敛项目状态：
#
#   building  执行中，已有节点产物落盘（用户在项目页实时能看到进度）
#   partial   任务失败/取消，已完成节点的产物保留 —— 半成品，能看、能改、能续跑
#   ready     任务全部完成且编译验证通过
#   broken    任务全部完成但编译验证未通过（文件都在，"能跑"不成立）
#
# 落盘是幂等的：同一 path 重复写只是覆盖，project.files 按 path 合并，
# 因此节点级 flush 与任务级 finalize 可以重复调用，重跑节点也不会产生重复记录。


async def _repair_broken_nodes(
    db: AsyncSession,
    task_id: str,
    owner_id: str,
    node_ids: list[str],
    verify: dict,
) -> bool:
    """把编译错误回灌给产出问题文件的节点，重跑一轮。

    没有这一步，编译验证只是"事后打分"：用户看到红字，只能自己改或重跑整个
    任务。有了它，"生成 → 编译 → 带着错误信息修复"才成为闭环。

    只重跑被定位到的节点（错误文件 → 归属节点），依赖它们的下游不动；
    只跑一轮，防止模型在同一个错误上无限循环。
    """
    result = await db.execute(
        select(SubTask).where(
            SubTask.task_id == task_id, SubTask.node_id.in_(node_ids)
        )
    )
    targets = list(result.scalars().all())
    if not targets:
        return False

    all_errors = [
        err
        for stage in (verify.get("stages") or [])
        for err in (stage.get("errors") or [])
    ]
    for st in targets:
        files = [
            str(f) for f in ((st.input_data or {}).get("files") or []) if isinstance(f, str)
        ]
        hint = [e for e in all_errors if any(f in e for f in files)]
        st.status = "pending"
        st.output_data = None
        st.error_message = None
        st.started_at = None
        st.completed_at = None
        st.input_data = {
            **(st.input_data or {}),
            "_repair_hint": "\n".join(hint or all_errors[:5])[:2000],
        }
    await db.commit()

    logger.warning(
        f"[Sandbox] 任务 {task_id[:8]} 编译未通过，回灌重跑节点: {', '.join(node_ids)}"
    )
    target_ids = [st.id for st in targets]
    for sid in target_ids:
        await subtask._execute_subtask_isolated(task_id, sid, owner_id)

    refreshed = await db.execute(
        select(SubTask)
        .where(SubTask.id.in_(target_ids))
        .execution_options(populate_existing=True)
    )
    after = list(refreshed.scalars().all())
    ok = any(st.status == "completed" for st in after)
    logger.info(
        f"[Sandbox] 修复轮结束：{sum(1 for st in after if st.status == 'completed')}"
        f"/{len(target_ids)} 个节点重新产出成功"
    )
    return ok
