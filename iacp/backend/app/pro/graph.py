"""Pro 执行面：LangGraph 编排 + PostgreSQL Checkpoint + 幂等重放。

设计要点（对应实施方案 6.2 / 7.1 / 7.3）：
- 唯一编排者是 LangGraph；未安装 langgraph 时使用等价的确定性循环，
  节点语义、Checkpoint 与恢复路径完全一致（保证本地/CI 可运行）；
- 业务事实仍在 Task/SubTask；Checkpoint 只保存图状态与恢复位置；
- 每个节点执行前查幂等记录，执行后更新 state_version 并写 Outbox；
- 执行锁与 Flash 共用 ``task:exec:{task_id}``，两档不会同时控制同一任务。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import TypedDict

from loguru import logger
from sqlalchemy import select

from app.config import settings
from app.core.redis_client import (
    acquire_lock,
    check_cancellation,
    clear_cancellation,
    clear_task_heartbeat,
    release_lock,
    touch_task_heartbeat,
)
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.pro import checkpoint as checkpoint_store
from app.pro import idempotency, outbox

PRO_ENGINE_VERSION = "pro-langgraph-v1"
TERMINAL_SUBTASK = ("completed", "failed", "cancelled")


class ProState(TypedDict, total=False):
    """LangGraph 状态：只承载编排位置与版本，业务事实仍在 Task/SubTask。"""

    task_id: str
    execution_id: str
    runtime_profile: str
    state_version: int
    current_node: str
    node_results: dict
    repair_count: int
    cancel_requested: bool
    done: bool
    graph_backend: str
    error: str


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def langgraph_available() -> bool:
    if not settings.pro_langgraph_enabled:
        return False
    try:
        from langgraph.graph import StateGraph  # noqa: F401
    except Exception:
        return False
    return True


def _pick_next(subtasks: list[SubTask]) -> tuple[SubTask | None, str]:
    """返回 (下一个可执行节点, 状态)。状态：ready / blocked / stalled / done。

    先全局找 ready（不同分支互不阻塞），只有完全找不到可执行节点时才把
    失败/依赖悬空上浮，避免因子任务顺序不同导致提前判失败。
    """
    by_node = {str(s.node_id): s for s in subtasks}
    remaining = [s for s in subtasks if s.status not in TERMINAL_SUBTASK]
    if not remaining:
        return None, "done"

    blocked: SubTask | None = None
    for st in remaining:
        deps = [str(d) for d in (st.dependencies or [])]
        dep_states = [by_node[d].status if d in by_node else "missing" for d in deps]
        if any(s in ("failed", "cancelled", "missing") for s in dep_states):
            blocked = blocked or st
            continue
        if all(s == "completed" for s in dep_states):
            return st, "ready"
    return blocked, "blocked" if blocked is not None else "stalled"


def _new_state(task: TaskModel, restored: dict | None) -> ProState:
    state = {
        "task_id": task.id,
        "execution_id": task.execution_id,
        "runtime_profile": "pro",
        "state_version": int(task.state_version or 0),
        "current_node": "",
        "node_results": {},
        "repair_count": 0,
        "cancel_requested": False,
        "done": False,
        "graph_backend": "builtin-loop",
    }
    if restored:
        state.update({k: v for k, v in restored.items() if k in state})
        state["done"] = False
    return state


async def _write_task_event(
    db,
    task: TaskModel,
    status: str,
    *,
    event_type: str = "task.status_changed",
    subtask: SubTask | None = None,
) -> None:
    task.state_version = int(task.state_version or 0) + 1
    payload = {
        "task_id": task.id,
        "execution_id": task.execution_id,
        "runtime_profile": "pro",
        "engine_version": task.engine_version or PRO_ENGINE_VERSION,
        "state_version": task.state_version,
        "status": status,
        "occurred_at": _utcnow_naive().isoformat() + "Z",
    }
    if subtask is not None:
        payload.update(
            {
                "subtask_id": subtask.id,
                "node_id": subtask.node_id,
                "agent_type": (subtask.input_data or {}).get("agent_type"),
            }
        )
    outbox.enqueue(
        db,
        event_id=f"evt_{uuid.uuid4().hex}",
        event_type=event_type,
        aggregate_id=task.id,
        partition_key=task.id,
        payload=payload,
    )


def _node_agent_type(st: SubTask) -> str:
    return str((st.input_data or {}).get("agent_type") or "code_agent")


def _knowledge_payload(task: TaskModel, st: SubTask) -> dict:
    return {
        "task_id": task.id,
        "execution_id": task.execution_id,
        "owner_id": task.owner_id or "",
        "node_id": str(st.node_id or ""),
        "agent_type": _node_agent_type(st),
        "description": st.description or "",
        "output": st.output_data or {},
        "timeout_seconds": 120,
    }


def _enqueue_node_knowledge_events(db, task: TaskModel, st: SubTask) -> None:
    """节点完成后生产知识整理与本体变更事件，让两个 Worker 真正有输入。"""
    base = _knowledge_payload(task, st)
    outbox.enqueue(
        db,
        event_id=f"evt_{uuid.uuid4().hex}",
        event_type="knowledge.organize_requested",
        aggregate_id=task.id,
        partition_key=task.id,
        payload=base,
    )
    outbox.enqueue(
        db,
        event_id=f"evt_{uuid.uuid4().hex}",
        event_type="ontology.changed",
        aggregate_id=task.id,
        partition_key=task.id,
        payload={
            "concept_id": f"agent:{base['agent_type']}",
            "name": base["agent_type"],
            "owner_id": base["owner_id"],
            "task_id": task.id,
            "node_id": base["node_id"],
            "occurred_at": _utcnow_naive().isoformat() + "Z",
        },
    )


def _schedule_local_node_side_effects(task: TaskModel, st: SubTask) -> None:
    """embedded 模式没有 Knowledge/Neo4j Worker，节点完成后就地补齐副作用。"""
    from app.core.execution_engine import _schedule_evidence_index
    from app.pro.extensions import sync_ontology_event

    base = _knowledge_payload(task, st)
    _schedule_evidence_index(
        base["agent_type"],
        base["description"],
        base["output"],
        task.id,
        task.owner_id or "",
        base["node_id"],
    )
    if settings.neo4j_enabled:
        payload = {
            "concept_id": f"agent:{base['agent_type']}",
            "name": base["agent_type"],
            "owner_id": base["owner_id"],
            "task_id": task.id,
            "node_id": base["node_id"],
            "occurred_at": _utcnow_naive().isoformat() + "Z",
        }
        bg = asyncio.create_task(sync_ontology_event(payload))
        _local_side_effect_tasks.add(bg)
        bg.add_done_callback(_local_side_effect_tasks.discard)


_local_side_effect_tasks: set[asyncio.Task] = set()


async def _step(state: ProState) -> ProState:
    """执行一个图节点（LangGraph 节点 / 确定性循环共用）。"""
    from app.core.execution_engine import (
        _execute_subtask_isolated,
        _finalize_project,
        _notify_terminal,
        _settle_aborted_project,
    )
    from app.core.execution_router import is_external_mode
    from app.db import async_session

    task_id = state["task_id"]

    # ① 读取任务与子任务，决定下一步
    async with async_session() as db:
        task = (
            await db.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one_or_none()
        if task is None or task.runtime_profile != "pro":
            state["done"] = True
            state["error"] = "task not owned by pro runtime"
            return state

        cancelling = bool(await check_cancellation(task_id)) or task.status == "cancelled"
        if task.status in ("failed", "completed") or cancelling:
            state["done"] = True
            state["current_node"] = "terminal"
            if cancelling and task.status not in ("cancelled",):
                subs = (
                    await db.execute(select(SubTask).where(SubTask.task_id == task_id))
                ).scalars().all()
                for st in subs:
                    if st.status not in TERMINAL_SUBTASK:
                        st.status = "cancelled"
                        st.completed_at = _utcnow_naive()
                task.status = "cancelled"
                await _write_task_event(db, task, "cancelled")
                await db.commit()
            await state_checkpoint(db, task, state)
            return state

        subs = (
            await db.execute(select(SubTask).where(SubTask.task_id == task_id))
        ).scalars().all()
        node, why = _pick_next(subs)

        if why == "done":
            statuses = {s.status for s in subs}
            if "failed" in statuses or "cancelled" in statuses:
                # 有节点失败/取消时绝不能把任务误判为 completed
                task.status = "failed" if "failed" in statuses else "cancelled"
                await _write_task_event(db, task, task.status)
                await db.commit()
                await _settle_aborted_project(task_id)
                await _notify_terminal(db, task, task.status)
                state["done"] = True
                state["current_node"] = task.status
                state["error"] = "terminal subtasks contain failed/cancelled"
                await state_checkpoint(db, task, state)
                return state

            task.status = "completed"
            await _write_task_event(db, task, "completed")
            await db.commit()
            await _finalize_project(db, task, "completed")
            await _notify_terminal(db, task, "completed")
            state["done"] = True
            state["current_node"] = "completed"
            await state_checkpoint(db, task, state)
            return state

        if why in ("blocked", "stalled"):
            # 上游失败或依赖悬空：把剩余节点收敛掉，任务明确失败
            for st in subs:
                if st.status not in TERMINAL_SUBTASK:
                    st.status = "cancelled"
                    st.error_message = "上游节点失败或依赖无法满足"
                    st.completed_at = _utcnow_naive()
            task.status = "failed"
            await _write_task_event(db, task, "failed")
            await db.commit()
            await _settle_aborted_project(task_id)
            await _notify_terminal(db, task, "failed")
            state["done"] = True
            state["current_node"] = "failed"
            state["error"] = f"No runnable node ({why})"
            await state_checkpoint(db, task, state)
            return state

        state["current_node"] = str(node.node_id)
        node_id = str(node.node_id)
        node_db_id = node.id
        owner_id = task.owner_id or ""
        execution_id = task.execution_id

    # ② 幂等：已完成的节点直接复用结果（崩溃发生在"副作用完成、状态未落库"时）
    idem_key = idempotency.build_key(execution_id, node_id, 0)
    async with async_session() as db:
        rec = await idempotency.get_record(db, idem_key)
        if rec is not None and rec.status == "completed":
            task = await db.get(TaskModel, task_id)
            st = await db.get(SubTask, node_db_id)
            if task is not None:
                await _apply_completed_result(db, task, st, rec.result_ref or {}, state)
            return state
        await idempotency.begin(db, idem_key, owner_id=owner_id)

    # ③ 交给 IACP 的节点执行契约（Agent 调用、结构校验、幂等落盘、验证）
    await touch_task_heartbeat(task_id)
    try:
        await _execute_subtask_isolated(task_id, node_db_id, owner_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 基础设施异常按重投上限处理
        async with async_session() as db:
            task = await db.get(TaskModel, task_id)
            if task is None:
                state["done"] = True
                return state
            attempts = int(task.dispatch_attempts or 0)
            if attempts >= settings.orphan_requeue_max_attempts:
                logger.error(
                    f"[Pro] 节点 {node_id} 异常且已达重投上限（{attempts}），任务将失败: {exc}"
                )
                raise
            task.dispatch_attempts = attempts + 1
            st = await db.get(SubTask, node_db_id)
            if st is not None and st.status not in TERMINAL_SUBTASK:
                st.status = "pending"
                st.started_at = None
                st.error_message = None
            state["repair_count"] = int(state.get("repair_count") or 0) + 1
            state["error"] = f"{type(exc).__name__}: {exc}"[:300]
            # save 内部 commit，同时持久化重投次数与子任务重置
            await state_checkpoint(db, task, state)
        logger.warning(
            f"[Pro] 节点 {node_id} 执行异常，第 {attempts + 1} 次重投: {exc}"
        )
        return state

    # ④ 结果落库 + state_version + Outbox + 幂等（同一事务）
    async with async_session() as db:
        task = await db.get(TaskModel, task_id)
        st = await db.get(SubTask, node_db_id)
        if task is None or st is None:
            state["done"] = True
            return state
        cancelling = task.status == "cancelled" or bool(await check_cancellation(task_id))
        if st.status == "completed":
            await idempotency.complete(
                db, idem_key, {"output": st.output_data or {}}, commit=False
            )
            state["node_results"][node_id] = "completed"
            if not cancelling:
                await _write_task_event(
                    db, task, st.status, event_type="subtask.status_changed", subtask=st
                )
                if is_external_mode():
                    # 外部模式由 Knowledge/Neo4j Worker 消费事件
                    _enqueue_node_knowledge_events(db, task, st)
                else:
                    # embedded 模式没有对应 Worker，直接就地补齐，避免事件堆在无人消费的 Stream
                    _schedule_local_node_side_effects(task, st)
        else:
            await idempotency.fail(
                db, idem_key, st.error_message or "node failed", commit=False
            )
            state["node_results"][node_id] = st.status or "failed"
            if not cancelling:
                await _write_task_event(
                    db, task, st.status or "failed",
                    event_type="subtask.status_changed", subtask=st,
                )
        # save 内部 commit：幂等记录、任务状态、Outbox、Checkpoint 一次提交
        await state_checkpoint(db, task, state)
        if cancelling:
            logger.warning(f"[Pro] 节点 {node_id} 完成时任务已被取消，保留取消终态")
    return state


async def _apply_completed_result(db, task, st, result: dict, state: dict) -> None:
    if st is not None and st.status != "completed":
        st.status = "completed"
        st.output_data = result.get("output") or st.output_data
        st.completed_at = _utcnow_naive()
        await _write_task_event(
            db, task, "completed", event_type="subtask.status_changed", subtask=st
        )
    state["node_results"][str(getattr(st, "node_id", ""))] = "completed"
    # 子任务状态、state_version、Outbox 与 Checkpoint 一次提交
    await state_checkpoint(db, task, state)


async def state_checkpoint(db, task: TaskModel, state: ProState) -> None:
    await checkpoint_store.save(
        db,
        execution_id=task.execution_id,
        task_id=task.id,
        state_version=int(task.state_version or 0),
        state=dict(state),
        engine_version=task.engine_version or PRO_ENGINE_VERSION,
    )


def _build_langgraph():
    from langgraph.graph import END, StateGraph

    graph = StateGraph(ProState)
    graph.add_node("step", _step)
    graph.set_entry_point("step")
    graph.add_conditional_edges(
        "step", lambda s: "step" if not s.get("done") else END, {"step": "step", END: END}
    )
    return graph.compile()


async def run_pro_execution(task_id: str, preclaimed: bool = False) -> dict:
    """执行 Pro 任务；进程重启后用最新 Checkpoint 续跑。"""
    from app.core.execution_engine import _fail_task
    from app.db import async_session

    lock_token = await acquire_lock(
        f"task:exec:{task_id}", ttl_seconds=settings.task_timeout + 300, retry_times=2
    )
    if lock_token is None:
        logger.warning(f"[Pro] 任务 {task_id} 已在执行中，跳过重复触发")
        return {"error": "task is already being executed"}

    try:
        async with async_session() as db:
            task = await db.get(TaskModel, task_id)
            if task is None:
                return {"error": "task not found"}
            if task.runtime_profile != "pro":
                logger.error(
                    f"[Pro] 拒绝执行非 Pro 任务 {task_id}（profile={task.runtime_profile}）"
                )
                return {"error": "runtime_profile mismatch"}
            if task.status not in ("pending", "running"):
                return {"error": f"task status is {task.status}, cannot start"}
            task.status = "running"
            task.engine_version = task.engine_version or PRO_ENGINE_VERSION
            await db.commit()
            restored = await checkpoint_store.load(db, task.execution_id)
            state = _new_state(task, restored)

        await touch_task_heartbeat(task_id)

        if langgraph_available():
            try:
                compiled = _build_langgraph()
                state["graph_backend"] = "langgraph"
                state = await compiled.ainvoke(state, {"recursion_limit": 500})
            except Exception as exc:  # noqa: BLE001 - 依赖/版本异常时回退
                logger.warning(f"[Pro] LangGraph 执行失败，回退确定性循环: {exc}")
                state["graph_backend"] = "builtin-loop"
                state["done"] = False
        if not state.get("done") and state.get("graph_backend") == "builtin-loop":
            while not state.get("done"):
                state = await _step(state)

        logger.info(
            f"[Pro] 任务 {task_id} 执行结束：status={state.get('current_node')} "
            f"backend={state.get('graph_backend')}"
        )
        return {"status": state.get("current_node"), "backend": state.get("graph_backend")}
    except asyncio.CancelledError:
        # 进程关闭 / 用户取消：不把 running 直接判 failed。
        # 用户取消时 API 已把任务置为 cancelled；进程关闭时保留 running，
        # 由心跳看门狗按重投上限恢复，避免每次滚动发布都制造一批失败任务。
        logger.warning(f"[Pro] 任务 {task_id} 执行协程被取消，保留状态交给取消信号/看门狗")
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[Pro] 任务 {task_id} 执行异常")
        await _fail_task(task_id, f"{type(exc).__name__}: {exc}")
        return {"error": str(exc)}
    finally:
        await release_lock(f"task:exec:{task_id}", lock_token)
        await clear_cancellation(task_id)
        await clear_task_heartbeat(task_id)
