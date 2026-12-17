"""`execution_engine` 的 failures 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import httpx
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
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
from app.core.redis_client import (
    publish_subtask_status,
    publish_task_status,
)
from app.core.time_utils import utcnow
from app.models.agent import Agent
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.services.agent_service import (
    heartbeat_status_case,
)


async def _fail_task(task_id: str, reason: str) -> None:
    """异常兜底：把仍处于 pending/running 的任务标记为 failed。

    除了任务本身，还要收敛两处残留状态：
    - 子任务：执行被取消/超时打断时，正在跑的子任务没有任何分支写终态，
      会永久停在 running，前端一直转圈；
    - Agent：被打断的执行走不到 _release_busy_agent()，会永久停在 busy。
    """
    from app.db import async_session
    try:
        async with async_session() as db:
            result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            task = result.scalar_one_or_none()
            if task and task.status in ("pending", "running"):
                task.status = "failed"
                profile = task.runtime_profile or "flash"
                engine_version = task.engine_version or (
                    "pro-langgraph-v1" if profile == "pro" else "flash-dag-v1"
                )
                event_extra = {
                    "runtime_profile": profile,
                    "engine_version": engine_version,
                }
                if profile == "pro":
                    # Pro 以数据库版本为准；Flash 版本由 Redis INCR 生成，
                    # 这里不能写一个更小的 DB 版本，否则失败事件会被前端当旧消息丢弃。
                    task.state_version = int(task.state_version or 0) + 1
                    event_extra["state_version"] = int(task.state_version)
                logger.error(f"任务 {task_id} 失败: {reason[:500]}")

                unfinished = await db.execute(
                    select(SubTask.id, SubTask.agent_id).where(
                        SubTask.task_id == task_id,
                        SubTask.status.in_(
                            ("pending", "waiting", "running", "healing", "verifying")
                        ),
                    )
                )
                rows = unfinished.all()
                subtask_ids = [r.id for r in rows]
                agent_ids = {r.agent_id for r in rows if r.agent_id}

                if subtask_ids:
                    # 条件更新：已是 cancelled 的不覆盖（取消是终态，优先级更高）
                    await db.execute(
                        update(SubTask)
                        .where(SubTask.id.in_(subtask_ids))
                        .where(SubTask.status != "cancelled")
                        .values(
                            status="failed",
                            error_message=reason[:500],
                            completed_at=utcnow(),
                        )
                    )
                if agent_ids:
                    now = utcnow()
                    await db.execute(
                        update(Agent)
                        .where(Agent.id.in_(agent_ids))
                        .where(Agent.status == "busy")
                        .values(
                            status=heartbeat_status_case(now),
                            last_task_finished_at=now,
                        )
                    )

                await db.commit()
                await publish_task_status(task_id, "failed", extra=event_extra)
                for sid in subtask_ids:
                    await publish_subtask_status(
                        task_id, sid, "failed", extra=event_extra
                    )
    except Exception:
        logger.exception(f"任务 {task_id} 标记失败时再次异常")


async def _cancel_agent_task(agent, task_id: str) -> None:
    """向 Agent 发送取消请求，确保重试不会与上一次调用并发。

    best-effort：Agent 不可达时只记日志；Agent 未在执行该任务时返回
    cancelled=false，也不会影响新的调用。
    """
    endpoint = (getattr(agent, "endpoint", "") or "").strip()
    if not endpoint:
        return
    token = ""
    if getattr(agent, "auth_token_enc", ""):
        try:
            from app.schemas.agent import decrypt_api_key

            token = decrypt_api_key(agent.auth_token_enc)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Retry] 解密 Agent 令牌失败: {exc}")
    token = token or settings.agent_task_token or settings.agent_token
    headers = {"X-Agent-Token": token} if token else {}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(
                endpoint.rstrip("/") + "/cancel",
                json={"task_id": task_id, "session_id": task_id},
                headers=headers,
            )
        logger.info(f"[Retry] 已请求 Agent 取消旧调用 task={task_id[:8]}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Retry] 取消旧调用失败 task={task_id[:8]}: {exc}")


async def _fail_subtask_on_gate_timeout(subtask_id: str, reason: str) -> None:
    """并发排队超时：把子任务标 failed 并写明原因。

    不用「静默放弃」是因为节点一直停在 waiting 会让整个任务卡在 running，
    前端看起来就是"卡住了"；明确失败至少能定位到是系统繁忙。
    """
    from app.db import async_session

    try:
        async with async_session() as session:
            row = await session.execute(
                select(SubTask).where(SubTask.id == subtask_id)
            )
            subtask = row.scalar_one_or_none()
            if subtask is None:
                return
            task_id = subtask.task_id
            result = await session.execute(
                update(SubTask)
                .where(SubTask.id == subtask_id)
                .where(SubTask.status.in_(("pending", "waiting")))
                .values(
                    status="failed",
                    error_message=f"系统繁忙：{reason}",
                    completed_at=utcnow(),
                )
            )
            await session.commit()
            if result.rowcount:
                await publish_subtask_status(task_id, subtask_id, "failed")
    except Exception as exc:
        logger.error(f"[Gate] 标记子任务 {subtask_id[:8]} 排队超时失败: {exc}")


async def _notify_terminal(db, task, status: str) -> None:
    """任务终态旁路通知：邮件不应影响编排结果，异常一律吞掉只记日志。"""
    try:
        from app.services.email_notifier import notify_task_terminal

        await notify_task_terminal(db, task, status)
    except Exception as exc:  # pragma: no cover - 旁路失败不影响任务
        logger.warning(f"[Email] 任务 {getattr(task, 'id', '?')} 终态通知异常: {exc}")


async def _finish_subtask(
    db: AsyncSession,
    subtask: SubTask,
    status: str,
    **fields,
) -> bool:
    """原子写入子任务终态，不覆盖已被取消端点写入的 cancelled。

    cancel 端点与执行引擎用不同 session（多 worker 下甚至是不同进程）。
    普通 ORM 赋值 + commit 会用旧的 status 覆盖 cancel 写入的 cancelled。
    这里用带 WHERE 条件的核心 UPDATE：只要当前库里已是 cancelled 就不写，
    返回 False 表示本次写入被取消状态拦截。
    """
    await db.flush()
    values = {"status": status, **fields}
    stmt = (
        update(SubTask)
        .where(SubTask.id == subtask.id)
        .where(SubTask.status != "cancelled")
        .values(**values)
    )
    result = await db.execute(stmt, execution_options={"synchronize_session": "fetch"})
    await db.commit()
    if result.rowcount == 0:
        # 库里已是 cancelled —— 刷新对象，避免后续 ORM 操作再用旧值覆盖
        await db.refresh(subtask)
        return False
    return True


async def _set_subtask_state(
    db: AsyncSession,
    subtask_id: str,
    from_statuses: tuple[str, ...],
    to_status: str,
    **values,
) -> bool:
    """条件推进子任务的中间状态（running→verifying→...）。

    中间态同样不能无条件赋值：cancel 端点与执行引擎是不同 session（多 worker
    下是不同进程），普通 ORM 赋值 + commit 会把刚写入的 cancelled 覆盖回
    verifying，随后引擎检测到取消只 publish 不落库，子任务就永久停在 verifying，
    前端节点一直转圈。返回 False 表示状态已被其它写入（通常是取消）改走。
    """
    await db.flush()
    stmt = (
        update(SubTask)
        .where(SubTask.id == subtask_id)
        .where(SubTask.status.in_(from_statuses))
        .values(status=to_status, **values)
    )
    result = await db.execute(stmt, execution_options={"synchronize_session": "fetch"})
    await db.commit()
    return result.rowcount > 0
