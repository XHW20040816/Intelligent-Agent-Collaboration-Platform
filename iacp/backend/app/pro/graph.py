"""Pro 执行面：LangGraph 编排 + PostgreSQL Checkpoint + 幂等重放。

设计要点（对应实施方案 6.2 / 6.3 / 7.1 / 7.3 / 7.8）：
- 编排者是 LangGraph；内置确定性循环只在显式 ``PRO_LANGGRAPH_ENABLED=false``
  时启用（同一组阶段函数、节点语义与 Checkpoint 一致），**不再**在"langgraph
  装不上/构建失败"时自动接管——缺依赖就是启动/执行错误，见
  `app/core/runtime_requirements.py`；
- 图采用实施方案 6.2 的标准节点链：
  load_task → prepare_context → build_or_load_plan → invoke_agent
    → validate_output → persist_artifacts → commit_state_and_outbox
    → next_ready_node；LangGraph 把每个阶段注册为真实图节点，
  确定性循环按相同顺序调用同一组阶段函数，两个 backend 语义一致；
- 业务事实仍在 Task/SubTask；Checkpoint 只保存图状态与恢复位置；
- 每个节点执行前查幂等记录，执行后更新 state_version 并写 Outbox；
- 修复回路（6.3）：code 节点验证失败时由审查节点（AutoGen 后端或内置）
  生成结构化诊断，注入 ``_repair_hint`` 后以新的 invocation_seq 重试，
  修复次数与诊断进入图状态；
- 执行锁与 Flash 共用 ``task:exec:{task_id}``，两档不会同时控制同一任务。
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Awaitable, Callable, TypedDict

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
from app.core.time_utils import utcnow
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.pro import checkpoint as checkpoint_store
from app.pro import idempotency, outbox

PRO_ENGINE_VERSION = "pro-langgraph-v1"
TERMINAL_SUBTASK = ("completed", "failed", "cancelled")

# 每个节点周期的瞬态标志：不进入 Checkpoint 恢复（恢复后由 load_task 重建）
_TRANSIENT_KEYS = ("skip_invoke", "requeued", "repaired")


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
    # —— 编排内部字段（6.2 节点链各阶段之间的传递）——
    pending_node_id: str
    pending_db_id: str
    invocation_seq: int
    skip_invoke: bool
    requeued: bool
    repaired: bool
    plan_reviewed: bool
    plan_backend: str
    diagnostics: list
    owner_id: str


def langgraph_available() -> bool:
    """能力探针：配置是否要求 LangGraph + 包是否可导入。

    只用于报告与自检，**不用于选路**。历史上调用方拿它当"能不能用"来
    决定走哪条实现，于是"包装不上"静默变成了另一种执行面；现在选路由
    ``graph_backend()`` 负责，装不上就是错误。
    """
    if not settings.pro_langgraph_enabled:
        return False
    try:
        from langgraph.graph import StateGraph  # noqa: F401
    except Exception:
        return False
    return True


def graph_backend() -> str:
    """执行面选路：只有显式关掉 LangGraph 才会走内置确定性循环。

    ``PRO_LANGGRAPH_ENABLED=true``（默认）时，langgraph 不可导入直接报错——
    不再"缺依赖就换个实现继续跑"。两条实现语义一致的承诺由文档挪进了
    配置：要跑内置循环，必须有人写下那一行。
    """
    if not settings.pro_langgraph_enabled:
        return "builtin-loop"
    if not langgraph_available():
        raise RuntimeError(
            "PRO_LANGGRAPH_ENABLED=true 但 langgraph 不可用：Pro 执行面没有"
            "'缺依赖就改走内置循环'的路径。装 requirements-pro.lock 里的依赖，"
            "或显式设置 PRO_LANGGRAPH_ENABLED=false（内置循环，语义等价但由你决定）。"
        )
    return "langgraph"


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
        "pending_node_id": "",
        "pending_db_id": "",
        "invocation_seq": 0,
        "skip_invoke": False,
        "requeued": False,
        "repaired": False,
        "plan_reviewed": False,
        "plan_backend": "",
        "diagnostics": [],
        "owner_id": task.owner_id or "",
    }
    if restored:
        # 瞬态标志不从 Checkpoint 恢复：恢复时由 load_task 重新判定
        state.update(
            {
                k: v
                for k, v in restored.items()
                if k in state and k not in _TRANSIENT_KEYS
            }
        )
        state["done"] = False
        state["skip_invoke"] = False
        state["requeued"] = False
        state["repaired"] = False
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
        "owner_id": task.owner_id or "",
        "execution_id": task.execution_id,
        "runtime_profile": "pro",
        "engine_version": task.engine_version or PRO_ENGINE_VERSION,
        "state_version": task.state_version,
        "trace_id": getattr(task, "trace_id", None) or "",
        "status": status,
        "occurred_at": utcnow().isoformat() + "Z",
    }
    if subtask is not None:
        payload.update(
            {
                "subtask_id": subtask.id,
                "node_id": subtask.node_id,
                "agent_type": (subtask.input_data or {}).get("agent_type"),
                # 图投影需要文件归属，才能回答"这个文件被哪些任务/节点改过"
                "files": list((subtask.input_data or {}).get("files") or []),
                "description": subtask.description or "",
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
            "occurred_at": utcnow().isoformat() + "Z",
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
            "occurred_at": utcnow().isoformat() + "Z",
        }
        bg = asyncio.create_task(sync_ontology_event(payload))
        _local_side_effect_tasks.add(bg)
        bg.add_done_callback(_local_side_effect_tasks.discard)


_local_side_effect_tasks: set[asyncio.Task] = set()


def _pro_model_caller() -> Callable[[list[dict]], Awaitable[str]]:
    """Pro 图内的统一模型调用入口（6.2/7.2：经 LangChain 适配层，诚实降级）。"""
    from app.db import async_session
    from app.pro.llm_adapter import pro_chat_completion

    async def call(messages: list[dict]) -> str:
        from app.core.llm_client import resolve_first_agent_config

        async with async_session() as db:
            config = await resolve_first_agent_config(db)
        result = await pro_chat_completion(config, messages, temperature=0.2)
        logger.debug(f"[ProGraph] 模型调用后端: {result.backend}")
        return result.text

    return call


def _pro_extension_model_config(owner_id: str = ""):
    """为 AutoGen 真实后端解析模型配置；未启用/未配置时返回 None。

    凭据来源与 Flash 一致：前端 Agents 页注册的 model/api_key/base_url
    加密入库，这里解密后交给 AutoGen，不依赖 backend/.env 的 LLM_* 变量。
    owner_id 用于锁定到任务所属用户自己的智能体，避免借用他人密钥。
    """
    from app.pro.extensions import autogen_available

    if not settings.pro_autogen_enabled or not autogen_available():
        return None

    async def _resolve():
        from app.core.llm_client import resolve_registered_agent_config
        from app.db import async_session

        async with async_session() as db:
            config = await resolve_registered_agent_config(
                db, owner_id=owner_id or None
            )
        if config is None:
            return None
        # AutoGen 0.4.9+ 同时支持 OpenAI 兼容与 Anthropic 两种格式；
        # 其他非法格式不进入 AutoGen，交给内置流程。
        fmt = getattr(config, "api_format", "openai_chat")
        fmt = getattr(fmt, "value", fmt)
        if str(fmt) not in ("openai_chat", "anthropic_messages"):
            return None
        return config

    return _resolve()


# ─── 6.2 标准节点链 ───────────────────────────────────────────────────


async def _phase_load_task(state: ProState) -> ProState:
    """① load_task：读取任务与子任务，处理取消/终态/依赖，选中下一节点。"""
    from app.core.execution_engine import (
        _finalize_project,
        _notify_terminal,
        _settle_aborted_project,
    )
    from app.db import async_session

    task_id = state["task_id"]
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
                        st.completed_at = utcnow()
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
                    st.completed_at = utcnow()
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
        if state.get("pending_node_id") != node_id:
            # 新节点周期：幂等键从 seq=0 重新计数；修复重试保持
            # pending_node_id 不变，invocation_seq 由 validate_output 递增
            state["pending_node_id"] = node_id
            state["pending_db_id"] = str(node.id)
            state["invocation_seq"] = 0
        state["skip_invoke"] = False
        state["requeued"] = False
        state["repaired"] = False
    return state


async def _phase_prepare_context(state: ProState) -> ProState:
    """② prepare_context：构建幂等键，命中既有结果时直接复用（重放安全）。"""
    if state.get("done"):
        return state
    from app.db import async_session

    execution_id = state["execution_id"]
    node_id = state.get("pending_node_id") or ""
    seq = int(state.get("invocation_seq") or 0)
    idem_key = idempotency.build_key(execution_id, node_id, seq)
    async with async_session() as db:
        rec = await idempotency.get_record(db, idem_key)
        task = await db.get(TaskModel, state["task_id"])
        if rec is not None and rec.status == "completed" and task is not None:
            st = await db.get(SubTask, state.get("pending_db_id") or "")
            await _apply_completed_result(db, task, st, rec.result_ref or {}, state)
            state["skip_invoke"] = True
            return state
        await idempotency.begin(db, idem_key, owner_id=task.owner_id if task else None)
    return state


async def _phase_build_or_load_plan(state: ProState) -> ProState:
    """③ build_or_load_plan：加载既有规划；开启审查时经规划/审查节点确认（7.8）。"""
    if state.get("done") or state.get("skip_invoke"):
        return state
    if state.get("plan_reviewed") or not settings.pro_plan_review_enabled:
        return state

    from app.db import async_session
    from app.pro.extensions import plan_with_review

    state["plan_reviewed"] = True  # 无论成败，一个 execution 只审查一次
    try:
        model_config = await _pro_extension_model_config(
            state.get("owner_id") or ""
        )
        result = await asyncio.wait_for(
            plan_with_review(
                "任务规划确认",
                f"任务 {state['task_id']} 的子任务拆解已在创建时生成，"
                "请确认拆解方案是否存在缺口（可接受时输出 APPROVED）。",
                _pro_model_caller(),
                model_config=model_config,
            ),
            timeout=settings.pro_extension_timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - 规划审查失败不阻断执行
        logger.warning(f"[Pro] 规划审查失败（已隔离）: {exc}")
        state["plan_backend"] = f"degraded:{type(exc).__name__}"
        state.setdefault("node_results", {})["__plan_review__"] = {
            "status": "degraded",
            "error": str(exc)[:300],
        }
        return state

    state["plan_backend"] = str(result.get("backend") or "")
    state.setdefault("node_results", {})["__plan_review__"] = {
        "status": "ok",
        "backend": result.get("backend"),
        "rounds": result.get("rounds"),
        "accepted": result.get("accepted"),
        "degraded": result.get("degraded") or "",
        "plan_summary": str(result.get("plan") or "")[:2000],
    }
    async with async_session() as db:
        task = await db.get(TaskModel, state["task_id"])
        if task is not None:
            await state_checkpoint(db, task, state)
    return state


async def _phase_invoke_agent(state: ProState) -> ProState:
    """④ invoke_agent：调用 Agent 并完成结构校验与产物落盘（IACP 节点契约）。"""
    if state.get("done") or state.get("skip_invoke"):
        return state
    from app.core.execution_engine import _execute_subtask_isolated
    from app.db import async_session

    task_id = state["task_id"]
    node_id = state.get("pending_node_id") or ""
    node_db_id = state.get("pending_db_id") or ""
    await touch_task_heartbeat(task_id)
    try:
        await _execute_subtask_isolated(task_id, node_db_id, state.get("owner_id") or "")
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
        state["requeued"] = True
        return state
    return state


async def _phase_validate_output(state: ProState) -> ProState:
    """⑤ validate_output：校验节点结果；code 节点失败时进入 6.3 修复回路。

    修复回路：审查节点（AutoGen 或内置）生成结构化诊断 → 注入
    ``_repair_hint`` → 以新的 invocation_seq 重新调度同一节点。
    """
    if state.get("done") or state.get("skip_invoke") or state.get("requeued"):
        return state
    from app.db import async_session

    node_id = state.get("pending_node_id") or ""
    node_db_id = state.get("pending_db_id") or ""
    async with async_session() as db:
        task = await db.get(TaskModel, state["task_id"])
        st = await db.get(SubTask, node_db_id)
        if task is None or st is None:
            return state
        if st.status != "failed":
            return state
        if _node_agent_type(st) != "code_agent":
            return state
        if int(state.get("repair_count") or 0) >= settings.pro_repair_max_rounds:
            logger.warning(
                f"[Pro] 节点 {node_id} 已达修复上限（{settings.pro_repair_max_rounds}），保持失败"
            )
            return state

        # —— 6.3 审查节点：结构化诊断 ——
        from app.pro.extensions import review_failure

        try:
            model_config = await _pro_extension_model_config(
                state.get("owner_id") or ""
            )
            diagnosis = await asyncio.wait_for(
                review_failure(
                    "code_agent",
                    st.description or "",
                    st.error_message or "编译/静态检查失败",
                    (st.output_data or {}).get("files") or {},
                    _pro_model_caller(),
                    model_config=model_config,
                ),
                timeout=settings.pro_extension_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - 诊断失败时用原始错误重试
            logger.warning(f"[Pro] 修复诊断失败，使用原始错误重试: {exc}")
            diagnosis = {
                "diagnosis": (st.error_message or "编译/静态检查失败")[:2000],
                "repair_suggestions": [],
                "backend": "degraded",
            }

        hint_parts = [str(diagnosis.get("diagnosis") or "").strip()]
        hint_parts += [str(s) for s in diagnosis.get("repair_suggestions") or []]
        repair_hint = "\n".join(p for p in hint_parts if p)[:2000] or (
            st.error_message or "编译/静态检查失败"
        )
        input_data = dict(st.input_data or {})
        input_data["_repair_hint"] = repair_hint
        st.input_data = input_data
        st.status = "pending"
        st.started_at = None
        st.error_message = None
        state["repair_count"] = int(state.get("repair_count") or 0) + 1
        state["invocation_seq"] = int(state.get("invocation_seq") or 0) + 1
        state.setdefault("diagnostics", []).append(
            {
                "node_id": node_id,
                "backend": diagnosis.get("backend"),
                "diagnosis": repair_hint[:500],
                "at_round": state["repair_count"],
            }
        )
        state["repaired"] = True
        logger.info(
            f"[Pro] 节点 {node_id} 验证失败，第 {state['repair_count']} 轮修复"
            f"（诊断后端={diagnosis.get('backend')}）"
        )
        await state_checkpoint(db, task, state)
    return state


async def _phase_persist_artifacts(state: ProState) -> ProState:
    """⑥ persist_artifacts：把节点结果写入幂等记录（结构校验已由节点契约完成）。"""
    if (
        state.get("done")
        or state.get("skip_invoke")
        or state.get("requeued")
        or state.get("repaired")
    ):
        return state
    from app.db import async_session

    idem_key = idempotency.build_key(
        state["execution_id"],
        state.get("pending_node_id") or "",
        int(state.get("invocation_seq") or 0),
    )
    async with async_session() as db:
        st = await db.get(SubTask, state.get("pending_db_id") or "")
        if st is None:
            return state
        if st.status == "completed":
            await idempotency.complete(db, idem_key, {"output": st.output_data or {}})
            state.setdefault("node_results", {})[state.get("pending_node_id") or ""] = "completed"
        else:
            await idempotency.fail(db, idem_key, st.error_message or "node failed")
            state.setdefault("node_results", {})[state.get("pending_node_id") or ""] = st.status or "failed"
    return state


async def _phase_commit_state_and_outbox(state: ProState) -> ProState:
    """⑦ commit_state_and_outbox：state_version、Outbox 与 Checkpoint 原子提交。"""
    if (
        state.get("done")
        or state.get("skip_invoke")
        or state.get("requeued")
        or state.get("repaired")
    ):
        return state
    from app.core.execution_router import is_external_mode
    from app.db import async_session

    async with async_session() as db:
        task = await db.get(TaskModel, state["task_id"])
        st = await db.get(SubTask, state.get("pending_db_id") or "")
        if task is None or st is None:
            return state
        cancelling = task.status == "cancelled" or bool(await check_cancellation(state["task_id"]))
        if not cancelling:
            await _write_task_event(
                db, task, st.status or "failed",
                event_type="subtask.status_changed", subtask=st,
            )
            if is_external_mode():
                # 外部模式由 Knowledge/Neo4j Worker 消费事件
                _enqueue_node_knowledge_events(db, task, st)
            else:
                # embedded 模式没有对应 Worker，直接就地补齐，避免事件堆在无人消费的 Stream
                _schedule_local_node_side_effects(task, st)
        # save 内部 commit：任务状态、Outbox、Checkpoint 一次提交
        await state_checkpoint(db, task, state)
        if cancelling:
            logger.warning(
                f"[Pro] 节点 {state.get('pending_node_id')} 完成时任务已被取消，保留取消终态"
            )
    return state


async def _phase_next_ready_node(state: ProState) -> ProState:
    """⑧ next_ready_node：清理瞬态标志，交回 load_task 决定下一个可执行节点。"""
    state["skip_invoke"] = False
    state["requeued"] = False
    state["repaired"] = False
    return state


PHASE_NODES = (
    ("load_task", _phase_load_task),
    ("prepare_context", _phase_prepare_context),
    ("build_or_load_plan", _phase_build_or_load_plan),
    ("invoke_agent", _phase_invoke_agent),
    ("validate_output", _phase_validate_output),
    ("persist_artifacts", _phase_persist_artifacts),
    ("commit_state_and_outbox", _phase_commit_state_and_outbox),
    ("next_ready_node", _phase_next_ready_node),
)


async def _apply_completed_result(db, task, st, result: dict, state: dict) -> None:
    if st is not None and st.status != "completed":
        st.status = "completed"
        st.output_data = result.get("output") or st.output_data
        st.completed_at = utcnow()
        await _write_task_event(
            db, task, "completed", event_type="subtask.status_changed", subtask=st
        )
    state["node_results"][str(getattr(st, "node_id", ""))] = "completed"
    # 子任务状态、state_version、Outbox 与 Checkpoint 一次提交
    await state_checkpoint(db, task, state)


async def state_checkpoint(db, task: TaskModel, state: ProState) -> None:
    # 版本取「任务行」与「内存图状态」的较大值：续跑时 _new_state 会把
    # Checkpoint 里的 state_version 恢复进图状态，而 task.state_version 是从
    # 数据库行重新起算的，可能低于已落盘快照的版本。只用 task 侧会让续跑写入
    # 被 checkpoint.save 的单调守卫判成"回退"而整段丢弃（已完成节点丢失）。
    version = max(int(task.state_version or 0), int(state.get("state_version") or 0))
    state["state_version"] = version
    await checkpoint_store.save(
        db,
        execution_id=task.execution_id,
        task_id=task.id,
        state_version=version,
        state=dict(state),
        engine_version=task.engine_version or PRO_ENGINE_VERSION,
    )


def _build_langgraph():
    """按实施方案 6.2 标准节点链构建 LangGraph 主执行图。"""
    from langgraph.graph import END, StateGraph

    graph = StateGraph(ProState)
    for name, fn in PHASE_NODES:
        graph.add_node(name, fn)
    graph.set_entry_point("load_task")
    names = [name for name, _ in PHASE_NODES]
    for prev, nxt in zip(names, names[1:], strict=False):
        graph.add_edge(prev, nxt)
    graph.add_conditional_edges(
        "next_ready_node",
        lambda s: "load_task" if not s.get("done") else END,
        {"load_task": "load_task", END: END},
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

        backend = graph_backend()
        state["graph_backend"] = backend
        if backend == "langgraph":
            # 构建失败不再回退内置循环：回退等于把"两条路径语义一致"的承诺
            # 变成一条没人测试过的路。失败就抛给外层 _fail_task，日志里留 traceback。
            compiled = _build_langgraph()
            attempts = 0
            while True:
                try:
                    state = await compiled.ainvoke(state, {"recursion_limit": 5000})
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 节点运行时异常
                    # 不能整段重放：已完成的节点可能已经产生副作用。从最近
                    # Checkpoint 恢复后重跑同一张图，已完成节点由幂等记录跳过。
                    attempts += 1
                    if attempts >= 2:
                        logger.error(f"[Pro] LangGraph 连续 {attempts} 次执行异常，判定任务失败: {exc}")
                        raise
                    logger.warning(
                        f"[Pro] LangGraph 节点执行异常，从最近 Checkpoint 重跑（第 {attempts} 次）: {exc}"
                    )
                    async with async_session() as db:
                        task_row = await db.get(TaskModel, task_id)
                        restored = (
                            await checkpoint_store.load(db, task_row.execution_id)
                            if task_row is not None
                            else {}
                        )
                        if task_row is not None:
                            state = _new_state(task_row, restored)
                    state["graph_backend"] = "langgraph"
                    state["done"] = False
        else:
            # 内置确定性循环：只有显式 PRO_LANGGRAPH_ENABLED=false 才会到这里
            while not state.get("done"):
                for _, phase in PHASE_NODES:
                    if state.get("done"):
                        break
                    state = await phase(state)

        logger.info(
            f"[Pro] 任务 {task_id} 执行结束：status={state.get('current_node')} "
            f"backend={state.get('graph_backend')} "
            f"repairs={state.get('repair_count')} plan_backend={state.get('plan_backend') or 'n/a'}"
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
