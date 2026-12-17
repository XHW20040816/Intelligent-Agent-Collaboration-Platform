import uuid
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import can_access_owned, get_db, require_user
from app.config import settings
from app.core.execution_router import (
    dispatch_after_commit,
    enqueue_pro_command,
    is_external_mode,
    normalize_profile,
)
from app.core.redis_client import (
    acquire_lock,
    clear_cancellation,
    publish_subtask_status,
    publish_task_status,
    release_lock,
    signal_cancel,
)
from app.core.submit_limits import check_submit_quota
from app.core.time_utils import utcnow
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.message import Message
from app.models.project import Project
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.services.agent_service import heartbeat_status_case

router = APIRouter(prefix="/executions", tags=["executions"])


async def _task_accessible(db: AsyncSession, task: TaskModel, user: dict) -> bool:
    """任务本身和其关联项目都必须属于当前用户（管理员除外）。

    项目转交只改 Project.owner_id，历史 Task.owner_id 仍是原 owner；只看
    task.owner_id 会让原 owner 继续 start/resume，把新 owner 的项目目录
    当成自己的执行上下文。
    """
    if not can_access_owned(task.owner_id, user):
        return False
    if task.intent_id:
        intent = await db.get(Intent, task.intent_id)
        if intent is not None and intent.project_id:
            project = await db.get(Project, intent.project_id)
            if project is not None and not can_access_owned(project.owner_id, user):
                return False
    return True


@router.post("/{task_id}/start")
async def start_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not await _task_accessible(db, task, user):
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status == "running":
        # 已经在跑（含双击的第二次请求）：409 而不是 400，语义上是"冲突"而非参数错误
        raise HTTPException(status_code=409, detail="任务已在执行中，请勿重复提交")
    if task.status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Task status is {task.status}, cannot start",
        )

    # 提交额度：闸门只管"同时跑几个"，排队任务照样烧 LLM，必须在入口限流。
    await check_submit_quota(user["id"], "task")

    profile = normalize_profile(getattr(task, "runtime_profile", None))

    # 原子认领：pending → running 由这里的条件 UPDATE 唯一决定。
    # 之前只做上面的状态判断就 spawn 后台任务，双击时两个请求都能通过校验并返回
    # 200；真正防重的是执行引擎的 Redis 锁，于是第二次请求"看起来启动成功、
    # 实际什么都没发生"。现在并发请求只有一个 rowcount=1，另一个直接 409。
    claimed = await db.execute(
        update(TaskModel)
        .where(TaskModel.id == task_id, TaskModel.status == "pending")
        .values(status="running")
    )
    if claimed.rowcount == 1 and is_external_mode() and profile == "pro":
        # Pro 命令与业务状态同一事务提交：API 重启不会丢失已提交执行请求
        enqueue_pro_command(db, task, "execution.requested")
    await db.commit()
    if claimed.rowcount != 1:
        await db.refresh(task)
        if task.status == "running":
            raise HTTPException(status_code=409, detail="任务已在执行中，请勿重复提交")
        raise HTTPException(
            status_code=400,
            detail=f"Task status is {task.status}, cannot start",
        )

    await dispatch_after_commit(task, preclaimed=True)
    return {
        "task_id": task_id,
        "status": "started",
        "runtime_profile": profile,
        "execution_id": getattr(task, "execution_id", None),
    }


@router.post("/{task_id}/resume")
async def resume_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """续跑：补跑没跑完的节点；任务已完成但编译不过时，只重跑坏文件的归属节点。

    这是"半成品/坏产物项目"的配套动作。没有它，用户面对 partial 或 broken
    项目只有两条路：手动改文件，或者整任务重跑——后者会把已经跑对的节点再
    花一遍时间和 token，而这正是部分落盘想避免的浪费。

    两种模式：
    - resume        failed/cancelled → 未完成节点重置为 pending
    - repair_broken completed 且项目 broken → 只重跑产出坏文件的节点
    """
    user = require_user(request)
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not await _task_accessible(db, task, user):
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status == "running":
        raise HTTPException(status_code=409, detail="任务正在执行中，请稍后再试")

    allowed = ("failed", "cancelled", "completed")
    if task.status not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"只有失败、已取消或编译未通过的任务可以续跑（当前状态 {task.status}）",
        )

    repair_broken = False
    target_nodes: list[str] = []
    broken_files: list[str] = []
    repair_hint = ""

    if task.status == "completed":
        # intent_id 可能为空（历史数据/无意图直接建的任务）：db.get(Model, None)
        # 会触发 SAWarning "fully NULL primary key identity"，后续版本会直接报错。
        intent = await db.get(Intent, task.intent_id) if task.intent_id else None
        project = (
            await db.get(Project, intent.project_id)
            if intent is not None and intent.project_id
            else None
        )
        if project is None:
            raise HTTPException(status_code=400, detail="任务已完成且没有关联项目，无需续跑")
        detail = project.status_detail or {}
        broken_nodes = [str(n) for n in (detail.get("broken_nodes") or [])]
        broken_files = [str(f) for f in (detail.get("broken_files") or [])]
        if (getattr(project, "status", "") or "") != "broken" and not broken_nodes:
            raise HTTPException(status_code=400, detail="任务已完成且编译通过，无需续跑")
        if not broken_nodes:
            # 坏文件不是本任务任何节点产出的（上一轮遗留）：重跑也修不到它
            raise HTTPException(
                status_code=409,
                detail=(
                    "编译未通过的文件不是本次任务的产物（历史遗留文件），"
                    "自动修复无从下手：请手动修改或删除后，在项目页点“重新验证”"
                ),
            )
        repair_broken = True
        target_nodes = broken_nodes
        verify_errors = [
            str(err)
            for stage in ((project.verify or {}).get("stages") or [])
            for err in (stage.get("errors") or [])
        ]
        repair_hint = "\n".join(verify_errors[:10])[:2000]

    await check_submit_quota(user["id"], "task")

    # 上一次执行的行锁可能还挂着（进程崩溃后要等 TTL）。此时 execute_task 会
    # 直接返回 "already being executed"，而接口已经把任务改回 pending ——
    # 用户以为续跑成功了，实际一个节点都不会动。先探一次锁，明确拒绝。
    probe = await acquire_lock(f"task:exec:{task_id}", ttl_seconds=5, retry_times=0)
    if probe is None:
        raise HTTPException(
            status_code=409, detail="上一次执行尚未收尾（执行锁未释放），请稍后再试"
        )
    await release_lock(f"task:exec:{task_id}", probe)

    # 原子认领：并发续跑只有一个能把任务改回 pending
    claimed = await db.execute(
        update(TaskModel)
        .where(TaskModel.id == task_id, TaskModel.status.in_(allowed))
        .values(status="pending")
    )
    await db.commit()
    if claimed.rowcount != 1:  # pragma: no cover - 并发抢占失败
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")

    subtasks = (
        await db.execute(select(SubTask).where(SubTask.task_id == task_id))
    ).scalars().all()
    resumed: list[str] = []
    kept: list[str] = []
    for st in subtasks:
        node = str(st.node_id or st.id)
        if repair_broken:
            if node not in target_nodes:
                kept.append(node)
                continue
        elif st.status == "completed":
            kept.append(node)
            continue
        st.status = "pending"
        st.output_data = None
        st.error_message = None
        st.started_at = None
        st.completed_at = None
        if isinstance(st.input_data, dict):
            # 上一轮修复轮留下的编译错误提示可能已经过期（文件已被手改过），
            # 带着旧提示续跑会把模型引向一个已不存在的问题。
            clean = dict(st.input_data)
            clean.pop("_repair_hint", None)
            if repair_hint:
                clean["_repair_hint"] = repair_hint
            st.input_data = clean
        resumed.append(node)

    if not resumed:
        raise HTTPException(status_code=409, detail="没有需要重跑的节点，请刷新后重试")

    profile = normalize_profile(getattr(task, "runtime_profile", None))
    task.engine_version = (
        "pro-langgraph-v1" if profile == "pro" else "flash-dag-v1"
    )
    if profile == "pro":
        # Flash 版本由 Redis 计数保证单调；抬高 DB 会让快照领先实时事件
        task.state_version = int(getattr(task, "state_version", 0) or 0) + 1
    if is_external_mode() and profile == "pro":
        enqueue_pro_command(db, task, "execution.requested", extra={"action": "resume"})
    await db.commit()

    # 取消信号必须清掉：否则续跑的节点一启动就检测到 cancel，立刻又变回 cancelled
    await clear_cancellation(task_id)

    await dispatch_after_commit(task, preclaimed=False)
    logger.info(
        f"[Execution] 任务 {task_id[:8]} {'编译修复' if repair_broken else '续跑'}"
        f"（{profile}）：重跑 {len(resumed)} 个节点（{', '.join(resumed) or '-'}），"
        f"保留 {len(kept)} 个已完成节点"
    )
    return {
        "task_id": task_id,
        "status": "resumed",
        "runtime_profile": profile,
        "mode": "repair_broken" if repair_broken else "resume",
        "resumed_nodes": resumed,
        "kept_nodes": kept,
        "broken_files": broken_files[:20],
    }


async def _cancel_remote_agents(db: AsyncSession, task_id: str, agent_ids: set[str]) -> None:
    """通知正在执行任务的 Agent 取消 LLM 调用（best-effort）。

    只写 Redis 取消信号不够：Agent 的 /task 一旦进入 LLM 调用就没有出口，
    长调用会继续占用实例；重试后还可能与旧请求并发。
    """
    if not agent_ids:
        return
    rows = await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))
    agents = rows.scalars().all()
    shared = (settings.agent_task_token or settings.agent_token or "").strip()
    async with httpx.AsyncClient(timeout=5) as client:
        for agent in agents:
            endpoint = (agent.endpoint or "").strip()
            if not endpoint:
                continue
            token = shared
            if getattr(agent, "auth_token_enc", ""):
                try:
                    from app.schemas.agent import decrypt_api_key

                    token = decrypt_api_key(agent.auth_token_enc) or shared
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        f"[Cancel] 解密 Agent {agent.id[:8]} 令牌失败: {exc}"
                    )
            headers = {"X-Agent-Token": token} if token else {}
            try:
                await client.post(
                    endpoint.rstrip("/") + "/cancel",
                    json={"task_id": task_id, "session_id": task_id},
                    headers=headers,
                )
            except Exception as exc:  # noqa: BLE001 - Agent 不可达不影响取消事实
                logger.warning(
                    f"[Cancel] 通知 Agent {agent.id[:8]} 取消失败: {exc}"
                )


@router.post("/{task_id}/cancel")
async def cancel_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    # 1. 检查任务是否存在且状态允许取消
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not await _task_accessible(db, task, user):
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in ("pending", "running"):
        raise HTTPException(status_code=400, detail=f"Task status is {task.status}, cannot cancel")

    # 2. 在 Redis 中写入取消信号（执行引擎轮询检测）
    await signal_cancel(task_id)

    # 3. 收集将被取消的子任务（先收集 ID，避免 scalar 被消费后无法复用）
    subtasks_pending = await db.execute(
        select(SubTask).where(
            SubTask.task_id == task_id,
            SubTask.status.in_(["pending", "waiting"]),
        )
    )
    subtasks_running = await db.execute(
        select(SubTask).where(
            SubTask.task_id == task_id,
            SubTask.status.in_(["running", "healing", "verifying"]),
        )
    )
    pending_list = subtasks_pending.scalars().all()
    running_list = subtasks_running.scalars().all()
    cancelled_ids = [st.id for st in pending_list + running_list]
    # 收集这些子任务占用的 Agent，取消后立即恢复其在线状态。
    # 否则用户取消后，执行引擎即使检测到信号并退出，Agent 也可能永久停在 busy。
    agent_ids = {st.agent_id for st in pending_list + running_list if st.agent_id}

    # 4. 批量标记为 cancelled
    for st in pending_list + running_list:
        st.status = "cancelled"

    # 5. task 状态直接标记为 cancelled
    task.status = "cancelled"
    profile = normalize_profile(getattr(task, "runtime_profile", None))
    if profile == "pro":
        task.state_version = int(getattr(task, "state_version", 0) or 0) + 1
    if is_external_mode() and profile == "pro":
        # Pro 的取消必须持久化：Worker 重启后仍能读到取消命令
        enqueue_pro_command(db, task, "execution.cancel_requested", extra={"action": "cancel"})

    # 6. 恢复被占用 Agent：只有心跳仍然新鲜的才回 online，否则直接 offline。
    #    无条件置 online 会让"已经没心跳的 Agent"被短暂显示为在线（最长一个
    #    worker 巡检周期），调度器还可能把新任务派给它。
    if agent_ids:
        now = utcnow()
        await db.execute(
            update(Agent)
            .where(Agent.id.in_(agent_ids))
            .where(Agent.status == "busy")
            .values(
                status=heartbeat_status_case(now),
                last_error=None,
                last_task_finished_at=now,
            )
        )

    await db.commit()

    # 通知 Agent 真正停止正在进行的 LLM 调用，避免取消后旧请求继续占用实例，
    # 以及重试时与旧调用并发。
    await _cancel_remote_agents(db, task_id, agent_ids)

    # 取消也要实时推送到前端：Pro 走 Outbox 的是“取消命令”，
    # 前端需要的是 task.status_changed；这里统一直接发 Redis 频道。
    event_extra = {
        "runtime_profile": profile,
        "engine_version": task.engine_version
        or ("pro-langgraph-v1" if profile == "pro" else "flash-dag-v1"),
    }
    if profile == "pro":
        event_extra["state_version"] = int(task.state_version)
    try:
        await publish_task_status(task_id, "cancelled", extra=event_extra)
        for sid in cancelled_ids:
            await publish_subtask_status(task_id, sid, "cancelled", extra=event_extra)
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响取消事实
        logger.warning(f"推送取消状态失败（不影响取消操作）: {exc}")

    # 6. 记录 CANCEL 消息（独立事务，SQLite 锁冲突时降级跳过）
    try:
        db.add(Message(
            id=str(uuid.uuid4()),
            msg_id=str(uuid.uuid4()),
            session_id=task_id,
            sender_id="orchestrator",
            receiver_id="*",
            performative="CANCEL",
            content={
                "action": "cancel_execution",
                "task_id": task_id,
                "cancelled_subtasks": cancelled_ids,
                "reason": "用户主动取消",
            },
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        await db.commit()
    except Exception as e:
        logger.warning(f"记录 CANCEL 消息失败（不影响取消操作）: {e}")
        await db.rollback()

    return {"task_id": task_id, "status": "cancelled", "runtime_profile": profile}
