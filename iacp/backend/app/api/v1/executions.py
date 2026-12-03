import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import can_access_owned, get_db, require_user
from app.config import settings
from app.core.concurrency import ConcurrencyWaitTimeout, task_gate
from app.core.execution_engine import _fail_task, execute_task
from app.core.redis_client import (
    acquire_lock,
    clear_cancellation,
    release_lock,
    signal_cancel,
    touch_task_heartbeat,
)
from app.core.submit_limits import check_submit_quota
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.message import Message
from app.models.project import Project
from app.models.task import SubTask
from app.models.task import Task as TaskModel

router = APIRouter(prefix="/executions", tags=["executions"])

# 强引用持有后台执行任务。asyncio 的事件循环只保留任务的弱引用，处理器返回后
# 局部变量销毁，长时间执行（Agent/LLM 调用几分钟）的任务对象可能在某个 GC
# 周期被回收，协程被静默中断——任务停在 running 直到看门狗兜底。
_background_tasks: set[asyncio.Task] = set()


async def _run_execution_with_timeout(task_id: str, preclaimed: bool = False) -> None:
    """带并发入场券与超时看门狗的后台执行入口。

    并发闸门放在这一层而不是 execute_task 内部，是为了让"排队"和"执行"分开：

    - 排队时间不计入 task_timeout，否则排队久了会被执行超时直接判失败；
    - 排队期间持续续任务心跳（on_wait），否则看门狗看到"running 但没心跳"
      会把还在排队的任务当成孤儿回收成 failed。

    没有闸门时，每层子任务无上限 gather，多个任务并发就会把 DB 连接池
    排到 pool_timeout，任务以"数据库连接超时"这种无关错误失败。
    """
    gate = task_gate()
    try:
        await gate.acquire(
            timeout=settings.concurrency_wait_timeout,
            on_wait=lambda: touch_task_heartbeat(task_id),
        )
    except ConcurrencyWaitTimeout as exc:
        logger.error(f"[Execution] 任务 {task_id} 排队超时: {exc}")
        await _fail_task(task_id, f"系统繁忙：{exc}")
        return

    try:
        await asyncio.wait_for(
            execute_task(task_id, preclaimed=preclaimed), timeout=settings.task_timeout
        )
    except asyncio.TimeoutError:
        logger.error(f"[Execution] 任务 {task_id} 执行超时（>{settings.task_timeout}s），标记 failed")
        await _fail_task(task_id, f"execution timeout after {settings.task_timeout}s")
    finally:
        gate.release()


@router.post("/{task_id}/start")
async def start_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not can_access_owned(task.owner_id, user):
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

    # 原子认领：pending → running 由这里的条件 UPDATE 唯一决定。
    # 之前只做上面的状态判断就 spawn 后台任务，双击时两个请求都能通过校验并返回
    # 200；真正防重的是执行引擎的 Redis 锁，于是第二次请求"看起来启动成功、
    # 实际什么都没发生"。现在并发请求只有一个 rowcount=1，另一个直接 409。
    claimed = await db.execute(
        update(TaskModel)
        .where(TaskModel.id == task_id, TaskModel.status == "pending")
        .values(status="running")
    )
    await db.commit()
    if claimed.rowcount != 1:
        await db.refresh(task)
        if task.status == "running":
            raise HTTPException(status_code=409, detail="任务已在执行中，请勿重复提交")
        raise HTTPException(
            status_code=400,
            detail=f"Task status is {task.status}, cannot start",
        )

    bg_task = asyncio.create_task(_run_execution_with_timeout(task_id, preclaimed=True))
    _background_tasks.add(bg_task)

    def _on_done(t: asyncio.Task):
        # 结束后释放强引用，避免集合无限增长
        _background_tasks.discard(t)
        try:
            t.result()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Execution] 后台任务异常 (task_id={task_id}): {e}", exc_info=True)

    bg_task.add_done_callback(_on_done)
    return {"task_id": task_id, "status": "started"}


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
    if not task or not can_access_owned(task.owner_id, user):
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
        intent = await db.get(Intent, task.intent_id)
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
    if claimed.rowcount != 1:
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
    await db.commit()

    # 取消信号必须清掉：否则续跑的节点一启动就检测到 cancel，立刻又变回 cancelled
    await clear_cancellation(task_id)

    bg_task = asyncio.create_task(_run_execution_with_timeout(task_id))
    _background_tasks.add(bg_task)

    def _on_done(t: asyncio.Task):
        _background_tasks.discard(t)
        try:
            t.result()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Execution] 续跑后台任务异常 (task_id={task_id}): {e}", exc_info=True)

    bg_task.add_done_callback(_on_done)
    logger.info(
        f"[Execution] 任务 {task_id[:8]} {'编译修复' if repair_broken else '续跑'}："
        f"重跑 {len(resumed)} 个节点（{', '.join(resumed) or '-'}），"
        f"保留 {len(kept)} 个已完成节点"
    )
    return {
        "task_id": task_id,
        "status": "resumed",
        "mode": "repair_broken" if repair_broken else "resume",
        "resumed_nodes": resumed,
        "kept_nodes": kept,
        "broken_files": broken_files[:20],
    }


@router.post("/{task_id}/cancel")
async def cancel_execution(task_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    # 1. 检查任务是否存在且状态允许取消
    result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = result.scalar_one_or_none()
    if not task or not can_access_owned(task.owner_id, user):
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

    # 6. 恢复被占用 Agent 为 online（条件更新，只动仍 busy 的，避免误伤其它状态）
    if agent_ids:
        await db.execute(
            update(Agent)
            .where(Agent.id.in_(agent_ids))
            .where(Agent.status == "busy")
            .values(status="online", last_error=None)
        )

    await db.commit()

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

    return {"task_id": task_id, "status": "cancelled"}
