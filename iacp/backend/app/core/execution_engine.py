import asyncio
import hashlib
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.code_index import (
    normalize_rel_path,
    syntax_error,
)
from app.core.concurrency import ConcurrencyWaitTimeout, evidence_slot, subtask_slot
from app.core.ioa_protocol import Performative, create_envelope, validate_envelope
from app.core.knowledge_base import ingest_evidence
from app.core.llm_client import (
    chat_completion_with_config,
    resolve_agent_config_by_id,
    resolve_first_agent_config,
    resolve_model_config,
    resolve_registered_agent_config,
)
from app.core.project_manifest import merge_dependency_file, validate_project_files
from app.core.redis_client import (
    acquire_lock,
    check_cancellation,
    clear_cancellation,
    clear_task_heartbeat,
    publish_subtask_status,
    publish_task_status,
    release_lock,
    touch_task_heartbeat,
)
from app.core.sanitize import redact_sensitive
from app.core.self_healing import (
    AdaptiveParams,
    AttemptContext,
    TaskCancelledError,
    self_healing_execute,
)
from app.core.skill_loader import get_skills_system_prompt
from app.core.task_orchestrator import topological_levels
from app.core.validator import validate_execution_result
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.message import Message
from app.models.project import Project
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.schemas.task import DAGNode
from app.services.agent_service import set_agent_busy, set_agent_error, set_agent_online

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

# 后台证据入库任务的强引用集合：事件循环只弱引用任务对象，不持有会被 GC 回收。
_evidence_tasks: set[asyncio.Task] = set()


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
                    timeout=EVIDENCE_INDEX_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            logger.warning(
                f"[SubTask] RAG 证据索引超时（>{EVIDENCE_INDEX_TIMEOUT_SECONDS:.0f}s），"
                f"已跳过（不影响任务状态）task={task_id[:8]}"
            )
        except Exception as exc:
            logger.warning(f"[SubTask] RAG 证据索引失败（不影响任务状态）: {exc}")

    task = asyncio.create_task(_run())
    _evidence_tasks.add(task)
    task.add_done_callback(_evidence_tasks.discard)

from app.core.agent_prompts import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_PROMPTS,
    build_agent_prompt,
    render_prompt,
)


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
                            completed_at=_utcnow_naive(),
                        )
                    )
                if agent_ids:
                    await db.execute(
                        update(Agent)
                        .where(Agent.id.in_(agent_ids))
                        .where(Agent.status == "busy")
                        .values(status="online", last_task_finished_at=_utcnow_naive())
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
                    completed_at=_utcnow_naive(),
                )
            )
            await session.commit()
            if result.rowcount:
                await publish_subtask_status(task_id, subtask_id, "failed")
    except Exception as exc:
        logger.error(f"[Gate] 标记子任务 {subtask_id[:8]} 排队超时失败: {exc}")


async def _execute_subtask_isolated(task_id: str, subtask_id: str, owner_id: str = "") -> None:
    """每个并发子任务使用独立 AsyncSession，避免共享 session 并发操作。

    进入前先拿并发槽位：排队中的子任务不持有数据库连接，否则连接池会先被
    排队者吃光，闸门就形同虚设。
    """
    from app.db import async_session

    try:
        # 排队期间续任务心跳：一层 8 个节点抢 2 个槽位时，排队可能持续几分钟，
        # 心跳 TTL 只有 120s，不断的话看门狗会把"仍在排队"的任务当孤儿回收。
        async with subtask_slot(
            task_id=task_id,
            on_wait=lambda: touch_task_heartbeat(task_id),
        ):
            async with async_session() as session:
                # 只取当前子任务与其依赖节点，避免每个节点都拉取全任务子任务（O(N²)）
                result = await session.execute(select(SubTask).where(SubTask.id == subtask_id))
                subtask = result.scalar_one_or_none()
                if subtask is None:
                    return

                by_node = {}
                deps = list(subtask.dependencies or [])
                if deps:
                    dep_result = await session.execute(
                        select(SubTask).where(
                            SubTask.task_id == task_id, SubTask.node_id.in_(deps)
                        )
                    )
                    by_node = {st.node_id: st for st in dep_result.scalars().all()}

                await _execute_subtask(session, subtask, by_node, owner_id)
    except ConcurrencyWaitTimeout as exc:
        logger.error(f"[Gate] 子任务 {subtask_id[:8]} 排队超时: {exc}")
        await _fail_subtask_on_gate_timeout(subtask_id, str(exc))


async def _notify_terminal(db, task, status: str) -> None:
    """任务终态旁路通知：邮件不应影响编排结果，异常一律吞掉只记日志。"""
    try:
        from app.services.email_notifier import notify_task_terminal

        await notify_task_terminal(db, task, status)
    except Exception as exc:  # pragma: no cover - 旁路失败不影响任务
        logger.warning(f"[Email] 任务 {getattr(task, 'id', '?')} 终态通知异常: {exc}")


async def execute_task(task_id: str, preclaimed: bool = False):
    """执行任务（后台运行，自行管理 DB session）。

    preclaimed：任务状态已由 /executions/{id}/start 原子认领为 running
    （pending → running 的条件 UPDATE 只允许一个请求成功），此时不能再按
    "只有 pending 才能启动" 校验，否则刚认领的任务会被自己拒掉。
    防重仍然只由 task:exec:{id} 执行锁保证。
    """
    from app.db import async_session

    try:
        async with async_session() as db:
            result = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            task = result.scalar_one_or_none()
            if not task:
                return {"error": "task not found"}
            if preclaimed and task.status == "running":
                # 已由入口接口认领，直接进入执行（下面仍会抢执行锁）
                pass
            elif task.status not in ("pending",):
                return {"error": f"task status is {task.status}, cannot start"}

            # 任务归属：证据入库时写入 metadata，供知识库按用户隔离检索
            # （getattr 兼容测试替身/旧数据中缺少 owner_id 的情况）
            owner_id = getattr(task, "owner_id", "") or ""

            # 分布式锁: 防止重复执行。TTL 需大于任务超时，否则长任务执行期间
            # 锁过期会被其它 worker 的启动恢复误判为孤儿任务。
            lock_ttl = settings.task_timeout + 300
            lock_token = await acquire_lock(
                f"task:exec:{task_id}", ttl_seconds=lock_ttl, retry_times=2
            )
            if lock_token is None:
                logger.warning(f"任务 {task_id} 已在执行中，跳过重复触发")
                return {"error": "task is already being executed"}

            # 项目状态是否已收敛（成功路径主动收敛；失败/取消在 finally 兜底）
            settled = False
            try:
                task.status = "running"
                await db.commit()
                # 执行心跳：进程存活期间周期性续期，崩溃后由看门狗回收任务
                await touch_task_heartbeat(task_id)
                await publish_task_status(task_id, "running")

                dag_def = task.dag_definition or {"nodes": [], "edges": []}
                dag_nodes = [
                    DAGNode(
                        node_id=n.get("node_id", ""),
                        agent_type=n.get("agent_type", ""),
                        description=n.get("description", ""),
                        dependencies=list(n.get("dependencies", [])),
                        files=list(n.get("files", []) or []),
                        priority=int(n.get("priority", 3) or 3),
                        acceptance=list(n.get("acceptance", []) or []),
                    )
                    for n in dag_def.get("nodes", [])
                ]
                try:
                    levels = topological_levels(dag_nodes)
                except (ValueError, KeyError) as e:
                    logger.error(f"任务 {task_id} DAG 不合法: {e}")
                    task.status = "failed"
                    await db.commit()
                    await publish_task_status(task_id, "failed")
                    return {"error": f"invalid DAG: {e}"}

                subtasks_result = await db.execute(
                    select(SubTask).where(SubTask.task_id == task_id)
                )
                all_subtasks = {st.node_id: st for st in subtasks_result.scalars().all()}

                if not dag_nodes or not all_subtasks:
                    logger.warning(f"任务 {task_id} 没有可执行节点，直接标记 failed")
                    task.status = "failed"
                    await db.commit()
                    await publish_task_status(task_id, "failed")
                    return {"error": "task has no executable subtasks"}

                for level in levels:
                    # 层间可能长时间没有子任务心跳（上一层的协程都结束了），
                    # 这里补一次续期，避免被看门狗误判为孤儿任务。
                    await touch_task_heartbeat(task_id)
                    if await check_cancellation(task_id):
                        logger.info(f"任务 {task_id} 收到取消信号，中止执行")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        return {"status": "cancelled"}

                    # 同一拓扑层内按显式 priority 从高到低启动：并发槽有限时，
                    # 高优先级节点先拿到槽；没有 priority 的旧数据按 3 处理。
                    level_tasks = sorted(
                        (all_subtasks[nid] for nid in level if nid in all_subtasks),
                        key=lambda st: (
                            -int(getattr(st, "priority", 3) or 3),
                            str(st.node_id or ""),
                        ),
                    )
                    for st in level_tasks:
                        if st.status == "pending":
                            st.status = "waiting"
                            await publish_subtask_status(st.task_id, st.id, "waiting")
                    await db.commit()

                    # 每个子任务独立 session，避免 AsyncSession 并发 IllegalStateChange
                    await asyncio.gather(*[
                        _execute_subtask_isolated(task_id, st.id, owner_id) for st in level_tasks
                    ])

                    # 子任务已在各自 session 中提交，强制用数据库最新值刷新身份映射
                    refreshed = await db.execute(
                        select(SubTask)
                        .where(SubTask.task_id == task_id)
                        .execution_options(populate_existing=True)
                    )
                    all_subtasks = {st.node_id: st for st in refreshed.scalars().all()}

                    # 取消端点可能在本层执行期间已提交 cancelled，必须优先于失败分支。
                    await db.refresh(task)
                    if task.status == "cancelled" or await check_cancellation(task_id):
                        for st in all_subtasks.values():
                            if st.status in ("pending", "waiting"):
                                st.status = "cancelled"
                                st.completed_at = _utcnow_naive()
                                await publish_subtask_status(st.task_id, st.id, "cancelled")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        await _notify_terminal(db, task, "cancelled")
                        return {"status": "cancelled"}

                    failed = [st for st in level_tasks if st.status == "failed"]
                    if failed:
                        blocked = [
                            st for st in all_subtasks.values()
                            if st.status in ("pending", "waiting")
                        ]
                        for st in blocked:
                            st.status = "cancelled"
                            st.error_message = "上游节点失败，已阻止后续执行"
                            st.completed_at = _utcnow_naive()
                            await publish_subtask_status(st.task_id, st.id, "cancelled")
                        task.status = "failed"
                        await db.commit()
                        await publish_task_status(task_id, "failed")
                        logger.error(
                            f"任务 {task_id} 上游节点失败，跳过后续层: "
                            f"{', '.join(st.node_id for st in failed)}"
                        )
                        return {"status": "failed"}

                    if any(st.status == "cancelled" for st in level_tasks):
                        for st in all_subtasks.values():
                            if st.status in ("pending", "waiting"):
                                st.status = "cancelled"
                                st.completed_at = _utcnow_naive()
                                await publish_subtask_status(st.task_id, st.id, "cancelled")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        await _notify_terminal(db, task, "cancelled")
                        return {"status": "cancelled"}

                # 取消优先级最高：取消端点可能已把 task 置为 cancelled，
                # 也可能刚写入取消信号，不能被子任务结果覆盖。
                await db.refresh(task)
                if task.status == "cancelled" or await check_cancellation(task_id):
                    for st in all_subtasks.values():
                        if st.status not in ("completed", "failed", "cancelled"):
                            st.status = "cancelled"
                    task.status = "cancelled"
                else:
                    all_done = all(
                        s.status in ("completed", "cancelled")
                        for s in all_subtasks.values()
                    )
                    task.status = "completed" if all_done else "failed"
                await db.commit()

                if task.status == "completed":
                    # 产物落盘 + 编译验证是后置副作用：磁盘/权限/沙箱错误
                    # 不能把已成功的任务倒退为 failed，但结论必须如实写进项目状态。
                    settled = True
                    try:
                        outcome = await _finalize_project(db, task, "completed")
                        # 编译没过 → 把错误回灌给出问题的节点，重跑一轮再验证。
                        # 这是"生成 → 编译 → 修复"闭环的唯一入口，只重跑一轮，
                        # 避免模型反复生成同类错误导致任务无限循环。
                        if (
                            settings.sandbox_repair_enabled
                            and outcome.get("status") == "broken"
                            and outcome.get("broken_nodes")
                        ):
                            repaired = await _repair_broken_nodes(
                                db, task_id, owner_id,
                                outcome["broken_nodes"],
                                outcome.get("verify") or {},
                            )
                            if repaired:
                                await _finalize_project(db, task, "completed")
                    except Exception as se:
                        logger.warning(
                            f"[ProjectSave] 任务 {task_id} 产物保存失败（不影响任务状态）: {se}"
                        )
                        try:
                            await db.rollback()
                        except Exception:
                            pass

                final_status = task.status
                await publish_task_status(task_id, final_status)
                await _notify_terminal(db, task, final_status)
                return {"status": task.status}
            finally:
                # 非正常结束（失败/取消/超时）也要收敛项目，否则项目永远停在
                # building，用户看到"生成中"却再也等不到结论。
                #
                # 这里刻意不再用 task.status 判断：执行超时是 asyncio.wait_for
                # 取消 execute_task，CancelledError 在 finally 里跑，此时任务状态
                # 还是 running（_fail_task 由外层超时处理器稍后才写），按状态判断
                # 会直接跳过收敛 —— 已完成节点的产物在磁盘上，但项目状态永远停在
                # building。改为看"有没有已完成节点"，由子任务终态决定 outcome。
                if not settled:
                    # 先把当前会话可能残留的写事务放掉：SQLite 下未提交的 flush
                    # 会占着写锁，收敛用的新会话会一直等到锁超时。
                    try:
                        await db.rollback()
                    except BaseException:
                        pass
                    await _settle_aborted_project(task_id)
                await release_lock(f"task:exec:{task_id}", lock_token)
                await clear_cancellation(task_id)
                await clear_task_heartbeat(task_id)
    except Exception as e:
        logger.exception(f"任务 {task_id} 执行异常，已标记 failed")
        await _fail_task(task_id, f"{type(e).__name__}: {e}")
        # 项目收敛已由上面的 finally 完成（独立会话），这里只补任务/子任务/Agent
        # 的终态，避免重复跑一遍落盘与编译验证。
        return {"error": str(e)}


# 中段导入：需在模块常量求值前完成 settings 加载，且避免与 paths 的循环导入
from app.core.paths import projects_root  # noqa: E402

PROJECTS_DIR = projects_root()

# Agent 回包上限：恶意 Agent 可返回超大 JSON 打爆 worker 内存。
# 8MB 足够正常产物（信封里的技能文本已另走落库省略），超限直接判失败。
_MAX_AGENT_RESPONSE_BYTES = 8 * 1024 * 1024


async def _read_response_json(resp: httpx.Response) -> dict:
    """按字节上限读取响应体，避免恶意 Agent 的无上限 JSON 耗尽内存。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > _MAX_AGENT_RESPONSE_BYTES:
            raise ValueError(
                f"Agent 响应超过 {_MAX_AGENT_RESPONSE_BYTES // (1024 * 1024)}MB，已拒绝"
            )
        chunks.append(chunk)
    return json.loads(b"".join(chunks).decode("utf-8"))


# 模型产出禁止写入的目录：node_modules 里的 tsc 会被验证流程当编译器执行，
# 允许模型写入等于把"生成项目"变成主机任意代码执行。manifest 的 .iacp
# 由 _write_manifest 直接拼路径，不走这里，因此无需例外。
_PROTECTED_DIRS = {
    "node_modules", "venv", ".venv", "env", "__pycache__", ".git",
    ".sandbox", ".iacp", ".pytest_cache", ".mypy_cache",
}


def _safe_project_path(root: Path, rel_path: str) -> Path:
    """将模型返回的相对路径安全地拼接到项目目录，拒绝路径穿越与保留目录。"""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p and p != "."]
    for part in parts:
        if part.lower() in _PROTECTED_DIRS:
            raise ValueError(f"禁止写入保留目录: {part}")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    if os.path.commonpath([str(candidate), str(root_resolved)]) != str(root_resolved):
        raise ValueError(f"非法文件路径: {rel_path}")
    return candidate

async def _resolve_project_dir(db: AsyncSession, task_id: str) -> Path | None:
    """按 task → intent → project 找到项目的磁盘目录。"""
    task_row = await db.execute(select(TaskModel).where(TaskModel.id == task_id))
    task = task_row.scalar_one_or_none()
    if not task or not task.intent_id:
        return None
    intent_row = await db.execute(select(Intent).where(Intent.id == task.intent_id))
    intent = intent_row.scalar_one_or_none()
    if not intent or not intent.project_id:
        return None
    return PROJECTS_DIR / intent.project_id


async def _load_existing_project_files(
    db: AsyncSession,
    task_id: str,
    paths: list[str],
    max_total: int = 120_000,
) -> dict[str, str]:
    """读取本节点要重写的文件现状。

    没有这一步，"在已有项目上加功能"是做不到的：模型只会凭空写出同名文件，
    把用户原来的实现整段覆盖掉。拿到现状后 prompt 里会明确要求保留现有接口。
    """
    if not paths:
        return {}
    project_dir = await _resolve_project_dir(db, task_id)
    if project_dir is None or not project_dir.is_dir():
        return {}

    out: dict[str, str] = {}
    used = 0
    for rel in paths:
        try:
            filepath = _safe_project_path(project_dir, rel)
        except ValueError:
            continue
        if not filepath.is_file():
            continue
        try:
            content = await asyncio.to_thread(filepath.read_text, "utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if used + len(content) > max_total:
            logger.warning(f"[Context] 已有文件总量超限，{rel} 不再注入")
            break
        out[rel] = content
        used += len(content)
    return out


async def _project_inventory(
    db: AsyncSession, task_id: str, limit: int = 200
) -> list[str]:
    """项目目录里已有的文件清单（只列路径，不含内容）。

    规划只列"这次要新建的文件"，但用户往往是"在已有项目上加功能"。
    不给清单的话，模型看不到已有模块，会重新造一遍同名文件并覆盖原实现。
    """
    project_dir = await _resolve_project_dir(db, task_id)
    if project_dir is None or not project_dir.is_dir():
        return []

    def _walk() -> list[str]:
        out: list[str] = []
        for root, dirs, names in os.walk(project_dir):
            # 依赖目录与 .iacp（项目元数据/manifest）不是项目内容，
            # 列进上下文只会白占 token，还可能被模型当成要改的文件。
            dirs[:] = [
                d for d in dirs
                if d not in (".iacp", "__pycache__", "node_modules", ".git", "venv", ".venv")
            ]
            for name in names:
                if name.endswith((".tmp", ".pyc")):
                    continue
                rel = Path(root, name).relative_to(project_dir).as_posix()
                out.append(rel)
                if len(out) >= limit:
                    return out
        return out

    try:
        return await asyncio.to_thread(_walk)
    except OSError as exc:
        logger.warning(f"[Context] 读取项目清单失败: {exc}")
        return []


def _auto_project_name(intent: Intent) -> str:
    """给自动创建的项目取一个可读名字：意图首行的前 24 个字符。"""
    raw = (intent.user_input or "").strip()
    first_line = raw.splitlines()[0] if raw else ""
    name = first_line.strip()[:24].strip()
    if not name:
        name = f"任务{(intent.id or '')[:8]}"
    return name


async def _resolve_or_create_project(
    db: AsyncSession, intent: Intent, fallback_owner_id: str = ""
) -> Project:
    """取意图关联的项目；没有关联就自动建一个，避免产物无处可落。

    前端"选择关联项目"是可选项：不选项目、也不勾"创建新项目"直接提交意图，
    是用户最容易走的一条路。此前 `_save_code_to_project` 遇到
    `intent.project_id is None` 直接 return，结果是任务显示"已完成"、
    但代码全部被丢弃（既不落盘，也没有任何项目可见）。

    这里改为兜底自动建项目并回填 `intent.project_id`，保证这条路径同样有产物。
    """
    if intent.project_id:
        result = await db.execute(select(Project).where(Project.id == intent.project_id))
        project = result.scalar_one_or_none()
        if project is not None:
            return project
        logger.warning(
            f"[ProjectSave] 意图 {intent.id[:8]} 关联的项目 {intent.project_id[:8]} 已不存在，重新创建"
        )

    # 项目 ID 由意图 ID 派生：多 worker 同时首次落盘时，两边会算出同一个 ID，
    # 后插入的那个撞主键而不是各自建一个项目（否则用户会看到两个同名项目，
    # 其中一个只有一半文件）。
    project_id = "proj_" + hashlib.sha1(intent.id.encode("utf-8")).hexdigest()[:16]
    existing = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if existing is not None:
        intent.project_id = existing.id
        await db.commit()
        return existing

    project = Project(
        id=project_id,
        name=_auto_project_name(intent),
        description="由意图执行自动创建",
        # 旧数据的 intent 可能没有 owner_id，用任务上的归属兜底，
        # 否则自动建出来的项目 owner 为空，只有管理员能看到，等于白建
        owner_id=intent.owner_id or fallback_owner_id or "",
        files=[],
        file_count=0,
        total_size=0,
    )
    db.add(project)
    try:
        await db.flush()
    except IntegrityError:
        # 并发首次落盘：另一个 worker 刚建好同一个项目
        await db.rollback()
        project = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one_or_none()
        if project is None:
            raise
        intent.project_id = project.id
        await db.commit()
        return project
    intent.project_id = project.id
    await db.commit()
    logger.info(
        f"[ProjectSave] 意图 {intent.id[:8]} 未关联项目，已自动创建：{project.name}"
    )
    return project


# ─── 产物落盘：节点级增量提交 ────────────────────────────────────────
#
# 语义变更：以前是"整任务成功才提交项目"——第三个节点挂掉，前两个节点的代码
# 一起丢，用户白跑十几分钟。现在改成**节点完成即落盘**，任务结束时再收敛项目
# 状态：
#
#   building  执行中，已有节点产物落盘（用户在项目页实时能看到进度）
#   partial   任务失败/取消，已完成节点的产物保留 —— 半成品，能看、能改、能续跑
#   ready     任务全部完成且编译验证通过
#   broken    任务全部完成但编译验证未通过（文件都在，"能跑"不成立）
#
# 落盘是幂等的：同一 path 重复写只是覆盖，project.files 按 path 合并，
# 因此节点级 flush 与任务级 finalize 可以重复调用，重跑节点也不会产生重复记录。

# 进程内按项目串行化写盘：同一层多个节点并发完成时，都去改 project.files 这个
# JSON 列，不加锁会互相覆盖（A 节点写的文件记录被 B 节点读到旧快照后写没）。
# key 带 loop id：测试/worker 各自的事件循环不能共用同一个 Lock。
_project_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _project_lock(project_id: str) -> asyncio.Lock:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    key = (loop_id, project_id)
    lock = _project_locks.get(key)
    if lock is None:
        # 换事件循环时清掉旧条目，避免字典随测试/重启无限增长
        if len(_project_locks) > 256:
            for stale in [k for k in _project_locks if k[0] != loop_id]:
                _project_locks.pop(stale, None)
        lock = asyncio.Lock()
        _project_locks[key] = lock
    return lock


@asynccontextmanager
async def _project_write_lease(project_id: str):
    """项目写的跨进程互斥：进程内 Lock + Redis 锁。

    进程内 asyncio.Lock 在 `uvicorn --workers > 1` 下形同虚设：两个 worker 各读
    一份 `project.files` 快照、各自整列覆盖，后提交的把前一个写的文件记录抹掉
    （磁盘文件还在，但项目页少文件、`file_count` 对不上）。

    拿不到 Redis 锁不阻塞写盘（磁盘写本身幂等、丢不起产物），但必须留日志：
    否则又退化成"看起来没事、其实丢记录"。
    """
    async with _project_lock(project_id):
        token: str | None = None
        lock_name = f"project:write:{project_id}"
        try:
            token = await acquire_lock(
                lock_name, ttl_seconds=120, retry_times=10, retry_delay=0.2
            )
        except Exception as exc:  # Redis 不可用：单进程靠本地锁，多进程靠行锁
            logger.debug(f"[ProjectSave] 获取项目写锁异常: {exc}")
        if token is None:
            logger.warning(
                f"[ProjectSave] 项目 {project_id[:8]} 未取得跨进程写锁，"
                "退化为单进程串行（多 worker 下可能丢文件记录）"
            )
        try:
            yield
        finally:
            if token:
                await release_lock(lock_name, token)


def _node_label(subtask: SubTask) -> str:
    node = str(subtask.node_id or subtask.id)
    desc = (subtask.description or "")[:40]
    return f"{node}({desc})" if desc else node


def _collect_planned(
    subtasks,
    *,
    statuses: tuple[str, ...] = ("completed",),
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """把子任务产物汇总成 path → {content, language, owners, nodes}。

    只收 completed 的节点：失败/取消节点的产出没有通过校验，写进项目只会
    让半成品里混入坏文件。

    返回 (planned, node_files)；node_files 用于把编译错误定位回具体节点。
    """
    planned: dict[str, dict] = {}
    node_files: dict[str, list[str]] = {}

    for st in subtasks:
        if statuses and st.status not in statuses:
            continue
        if not st.output_data:
            continue
        node = str(st.node_id or st.id)
        label = _node_label(st)
        # 规划类产物是文本计划，不是源码，不能写进项目目录
        if (
            "plan" in st.output_data
            and "code" not in st.output_data
            and "files" not in st.output_data
        ):
            continue

        if isinstance(st.output_data.get("files"), dict):
            lang = st.output_data.get("language", "python")
            for raw_path, content in st.output_data["files"].items():
                if raw_path.startswith("_"):
                    continue  # 跳过 _language 等元数据
                if not isinstance(content, str) or not content.strip():
                    continue
                rel = normalize_rel_path(raw_path)
                if not rel:
                    logger.warning(f"[ProjectSave] 跳过非法路径: {raw_path}")
                    continue
                slot = planned.setdefault(
                    rel, {"content": "", "language": lang, "owners": [], "nodes": []}
                )
                # 同一路径出现不同内容：不再“后写者覆盖”。保留首份内容只用于
                # 诊断，落盘阶段会跳过该文件并把项目判 broken，避免静默丢代码。
                if slot["content"] and slot["content"] != content:
                    slot["conflict"] = True
                    conflict_nodes = slot.setdefault(
                        "conflict_nodes", list(slot.get("nodes") or [])
                    )
                    if node not in conflict_nodes:
                        conflict_nodes.append(node)
                    if label not in slot["owners"]:
                        slot["owners"].append(label)
                    if node not in slot["nodes"]:
                        slot["nodes"].append(node)
                    bucket = node_files.setdefault(node, [])
                    if rel not in bucket:
                        bucket.append(rel)
                    continue
                slot["content"] = content
                slot["language"] = lang
                if label not in slot["owners"]:
                    slot["owners"].append(label)
                if node not in slot["nodes"]:
                    slot["nodes"].append(node)
                bucket = node_files.setdefault(node, [])
                if rel not in bucket:
                    bucket.append(rel)
        else:
            code = st.output_data.get("code") or st.output_data.get("tests") or ""
            if not code:
                continue
            lang = st.output_data.get("language", "python")
            ext = LANG_EXT.get(lang, "py")
            safe_type = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in node)
            # 文件名按节点稳定生成：节点级 flush 与最终 finalize 会重复收集，
            # 用递增序号会导致同一节点产出两个名字的文件。
            filename = f"{safe_type}.{ext}" if safe_type else f"generated.{ext}"
            planned[filename] = {
                "content": code,
                "language": lang,
                "owners": [label],
                "nodes": [node],
            }
            bucket = node_files.setdefault(node, [])
            if filename not in bucket:
                bucket.append(filename)

    return planned, node_files


def _write_manifest(project_dir: Path, data: dict) -> None:
    """把"这批文件是怎么来的"写到 .iacp/manifest.json。

    没有它，用户看到半成品项目只能看到文件列表，不知道哪个节点没跑完、
    哪个文件是哪个节点写的、编译为什么没过。目录以 . 开头，不会混进项目
    文件清单与上下文注入。
    """
    try:
        meta_dir = project_dir / ".iacp"
        meta_dir.mkdir(parents=True, exist_ok=True)
        target = meta_dir / "manifest.json"
        tmp = target.with_name("manifest.json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, target)
    except OSError as exc:
        logger.warning(f"[ProjectSave] 写 manifest 失败: {exc}")


def _missing_entry_files(
    subtasks, project_dir: Path, spec: dict
) -> tuple[list[str], list[str]]:
    """规划声明的入口文件是否真的落到了磁盘上。

    返回 (缺失的入口路径, 声明过它的节点 ID)。

    为什么单独查：`compileall` 少一个文件不会报错，`_pick_entries` 找不到声明的
    入口时会静默退化成"随便找个 main.py"，于是"入口都没生成"的项目拿到
    "编译验证通过"。缺件属于"一定起不来"，必须判失败，并且要能定位回节点，
    否则自动修复只重跑编译出错的节点，漏掉该写却没写的那个。
    """
    entries: list[str] = []
    for item in (spec or {}).get("entry_points") or []:
        if not isinstance(item, str):
            continue
        rel = normalize_rel_path(item)
        if rel and rel not in entries:
            entries.append(rel)
    if not entries:
        return [], []

    missing: list[str] = []
    for rel in entries:
        try:
            exists = (Path(project_dir) / rel).is_file()
        except OSError:
            exists = False
        if not exists:
            missing.append(rel)
    if not missing:
        return [], []

    owners: list[str] = []
    for st in subtasks:
        files = {
            normalize_rel_path(str(f))
            for f in ((st.input_data or {}).get("files") or [])
            if isinstance(f, str)
        }
        if any(m in files for m in missing):
            node = str(st.node_id or st.id)
            if node not in owners:
                owners.append(node)
    return missing, owners


async def _persist_planned(
    db: AsyncSession,
    task: TaskModel,
    planned: dict[str, dict],
    *,
    phase: str = "node",
) -> dict:
    """把一批产物写到项目目录并更新项目记录。

    phase="node"   节点完成时的增量提交（状态置 building）
    phase="final"  任务结束时的收敛提交（状态由调用方决定）
    """
    out: dict = {
        "project": None,
        "written": [],
        "conflicts": {},
        "skipped_conflicts": [],
        "report": None,
    }
    if not planned:
        return out

    intent_result = await db.execute(select(Intent).where(Intent.id == task.intent_id))
    intent = intent_result.scalar_one_or_none()
    if not intent:
        return out

    project = await _resolve_or_create_project(
        db, intent, fallback_owner_id=getattr(task, "owner_id", "") or ""
    )
    project_dir = PROJECTS_DIR / project.id
    conflicts = {
        p: list(v.get("owners") or [])
        for p, v in planned.items()
        if len(v.get("owners") or []) > 1 or v.get("conflict")
    }
    out["project"] = project
    out["conflicts"] = conflicts
    out["skipped_conflicts"] = [
        {
            "path": p,
            "owners": list(v.get("owners") or []),
            "nodes": list(v.get("conflict_nodes") or v.get("nodes") or []),
        }
        for p, v in planned.items()
        if v.get("conflict")
    ]

    async with _project_write_lease(project.id):
        # 拿到锁后再读一次项目行：另一个 worker 可能刚提交过一批文件记录，
        # 用进来时的旧快照合并会把它的记录抹掉。PostgreSQL 下顺带加行锁，
        # 即使 Redis 不可用也能保证"读 → 合并 → 写"不被并发穿插。
        try:
            locked = await db.execute(
                select(Project)
                .where(Project.id == project.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            project = locked.scalar_one_or_none() or project
        except Exception as exc:
            logger.debug(f"[ProjectSave] 获取项目行锁失败（继续写盘）: {exc}")

        project_dir.mkdir(parents=True, exist_ok=True)

        # 共享卷配额：模型产物是主要磁盘写入方，不设上限时一个账号可以靠
        # 反复提交任务把卷写满，拖垮所有租户的落盘与 DB 写入。
        # 覆盖写只计净增量；超限让任务以明确原因失败（而不是静默不落盘）。
        existing_sizes = {
            info.get("path"): int(info.get("size") or 0)
            for info in (project.files or [])
            if isinstance(info, dict) and info.get("path")
        }
        incoming_bytes = 0
        for rel, slot in planned.items():
            try:
                incoming_bytes += max(
                    0,
                    len(str(slot.get("content") or "").encode("utf-8"))
                    - existing_sizes.get(rel, 0),
                )
            except Exception:  # noqa: BLE001 - 估算失败按 0 处理，不阻断落盘
                continue
        from app.services.storage_quota import (
            StorageQuotaExceeded,
            assert_within_quota,
        )

        try:
            await assert_within_quota(db, project.owner_id, incoming_bytes)
        except StorageQuotaExceeded as exc:
            logger.error(f"[ProjectSave] {exc}")
            # 上面可能已经拿到项目行的 FOR UPDATE 锁：不释放的话，后续用
            # 独立会话收敛/失败落库会等这把锁，表现为任务卡在 running。
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001 - 回滚失败由连接关闭兜底
                pass
            raise

        file_infos: list[dict] = []
        for rel, slot in sorted(planned.items()):
            # 规划/运行期发现同一文件有不同内容：拒绝写入，避免“后写者
            # 静默覆盖先写者”。具体冲突在 _finalize_project 里转成验证失败，
            # 让项目进入 broken 并触发按节点修复，而不是当作成功。
            if slot.get("conflict"):
                logger.error(
                    f"[ProjectSave] 拒绝写入冲突文件 {rel}："
                    f"节点 {', '.join(str(n) for n in (slot.get('conflict_nodes') or []))}"
                )
                continue
            content = slot["content"]
            try:
                filepath = _safe_project_path(project_dir, rel)
            except ValueError as e:
                logger.warning(f"[ProjectSave] 跳过非法路径: {e}")
                continue

            # 依赖清单与已有内容合并（多节点各自产出时的关键）
            if filepath.is_file():
                try:
                    old = await asyncio.to_thread(filepath.read_text, "utf-8")
                except (OSError, UnicodeDecodeError):
                    old = ""
                merged = merge_dependency_file(rel, old, content)
                if merged != content:
                    logger.info(
                        f"[ProjectSave] 合并依赖清单 {rel}（已有 {len(old)} → {len(merged)} 字符）"
                    )
                content = merged

            err = syntax_error(rel, content)

            def _write(target: Path = filepath, text: str = content) -> int:
                target.parent.mkdir(parents=True, exist_ok=True)
                # 临时名带 pid + 随机后缀：固定 ".tmp" 在同一项目并发写入
                # （两个子任务改同一批文件）时会互相覆盖，写出半截内容；
                # finally 里清理，避免进程中断把临时文件留在项目树里。
                tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    tmp.write_text(text, encoding="utf-8")
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                return target.stat().st_size

            try:
                size = await asyncio.to_thread(_write)
            except OSError as e:
                logger.error(f"[ProjectSave] 写入 {rel} 失败: {e}")
                continue

            info = {
                "path": rel,
                "size": size,
                "owners": slot["owners"],
                "valid": err is None,
                "node": ",".join(slot.get("nodes") or []),
            }
            if err:
                info["syntax_error"] = err
                logger.warning(f"[ProjectSave] {rel} 语法有问题: {err}")
            if rel in conflicts:
                info["conflict"] = True
            file_infos.append(info)
            out["written"].append(info)

        if not file_infos:
            return out

        # 节点重跑后，上一轮产出的文件可能已经不在这次的产物里（典型：模型上轮
        # 把 "<tool_call>" 写成了 4.py，这轮改成 tests/test_auth.py）。旧文件留在
        # 磁盘上会让沙箱一直编译失败，"修复坏节点"永远修不好，所以这里把
        # 本次跑过、且本轮不再产出的旧文件清掉。
        touched_nodes = {
            str(n) for slot in planned.values() for n in (slot.get("nodes") or [])
        }
        current_paths = {info["path"] for info in file_infos}
        pruned: list[dict] = []
        for info in list(project.files or []):
            if not isinstance(info, dict) or not info.get("path"):
                continue
            path = info["path"]
            if path in current_paths:
                continue
            record_nodes = {
                n.strip() for n in str(info.get("node") or "").split(",") if n.strip()
            }
            # 只清理「本轮重跑节点独占」的旧文件：多节点共用的、或别的节点产出
            # 的文件一律保留，避免修复一个节点把别的节点成果删掉。
            if not record_nodes or not record_nodes.issubset(touched_nodes):
                continue
            try:
                stale = _safe_project_path(project_dir, path)
            except ValueError:
                continue
            try:
                if stale.is_file():
                    stale.unlink()
            except OSError as exc:
                logger.warning(f"[ProjectSave] 清理旧产物 {path} 失败: {exc}")
                continue
            pruned.append(info)
        if pruned:
            logger.info(
                f"[ProjectSave] 清理节点重跑后的旧产物 {len(pruned)} 个: "
                f"{', '.join(str(i.get('path')) for i in pruned[:5])}"
            )
            pruned_paths = {str(i.get("path")) for i in pruned}
            project.files = [
                info
                for info in (project.files or [])
                if not (isinstance(info, dict) and str(info.get("path")) in pruned_paths)
            ]

        # 以 path 为键合并：重复执行同一任务时覆盖旧记录，避免文件列表膨胀
        by_path: dict[str, dict] = {}
        for info in list(project.files or []):
            if isinstance(info, dict) and info.get("path"):
                by_path[info["path"]] = info
        for info in file_infos:
            by_path[info["path"]] = info

        existing_files = list(by_path.values())
        project.files = existing_files
        project.file_count = len(existing_files)
        project.total_size = sum(int(f.get("size", 0)) for f in existing_files)
        if phase == "node" and (getattr(project, "status", None) or "ready") != "building":
            # 执行期间一律 building：上一轮可能是 partial/broken，用户点开项目页
            # 应该看到"正在生成"，而不是上一轮的结论。
            project.status = "building"
        await db.commit()

    logger.info(
        f"[ProjectSave/{phase}] 项目 {project.name}：写盘 {len(file_infos)} 个文件，"
        f"累计 {project.file_count} 个，冲突 {len(conflicts)}"
    )
    return out


async def _flush_subtask_output(task_id: str, subtask_id: str) -> None:
    """节点完成即落盘（独立会话，失败不影响任务推进）。

    这是"部分落盘"的入口：只要某个节点产出了合格代码，它在磁盘上就已经存在，
    后面任何节点挂掉都不会把它带走。
    """
    from app.db import async_session

    try:
        async with async_session() as db:
            subtask = (
                await db.execute(select(SubTask).where(SubTask.id == subtask_id))
            ).scalar_one_or_none()
            if subtask is None or subtask.status != "completed":
                return
            task = (
                await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                return
            planned, _ = _collect_planned([subtask])
            if not planned:
                return
            # 增量落盘只允许写"本节点独占"的文件：如果同一路径在 DAG 里
            # 还被别的节点声明，先不写，交给最终 _collect_planned 做冲突判定。
            # 否则节点 B 的增量提交会立刻覆盖节点 A 刚写的内容。
            dag_def = getattr(task, "dag_definition", None)
            owners_by_file: dict[str, set[str]] = {}
            if isinstance(dag_def, dict):
                for n in dag_def.get("nodes") or []:
                    nid = str(n.get("node_id") or "")
                    for f in n.get("files") or []:
                        owners_by_file.setdefault(
                            normalize_rel_path(str(f)), set()
                        ).add(nid)
            allowed: dict = {}
            for rel, slot in planned.items():
                owners = owners_by_file.get(normalize_rel_path(rel))
                if owners and owners != {str(subtask.node_id)}:
                    logger.warning(
                        f"[ProjectSave] 节点 {subtask.node_id} 试图写非独占文件 "
                        f"{rel}（归属 {sorted(owners)}），延迟到最终收敛"
                    )
                    continue
                allowed[rel] = slot
            if not allowed:
                return
            out = await _persist_planned(db, task, allowed, phase="node")
            if out.get("skipped_conflicts"):
                logger.error(
                    f"[ProjectSave] 节点 {subtask.node_id} 产出与其它节点冲突，"
                    f"已拒绝写入: {[i['path'] for i in out['skipped_conflicts']]}"
                )
    except Exception as exc:
        logger.warning(f"[ProjectSave] 节点产物落盘失败（不影响任务）: {exc}")


async def _settle_aborted_project(task_id: str) -> dict:
    """任务被中止（失败/取消/超时/异常）后收敛项目：独立会话，尽力而为。

    为什么单独开 session：中止时 execute_task 手里的会话可能已被 rollback 或
    正处在 CancelledError 传播中，拿它写库会把"保住已完成产物"这件事也一起带走。

    为什么按子任务终态判断而不是任务状态：执行超时是 wait_for 取消协程，
    task.status 此刻仍是 running；只有子任务状态能说明"到底跑完了几个节点"。

    一个节点都没完成时直接返回：没有产物可保，不应该在项目页留下一个空的
    "半成品"。
    """
    from app.db import async_session

    try:
        async with async_session() as db:
            task = (
                await db.execute(select(TaskModel).where(TaskModel.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                return {}
            subtasks = list(
                (await db.execute(select(SubTask).where(SubTask.task_id == task_id)))
                .scalars()
                .all()
            )
            if not any(st.status == "completed" for st in subtasks):
                return {}
            if getattr(task, "status", "") == "cancelled":
                outcome = "cancelled"
            else:
                outcome = "failed"

            # 被强行中断的节点会停在 running/waiting/verifying：不就地收敛的话，
            # manifest 里会写进"永远在执行"的节点，续跑时也无法从干净的终态开始。
            unfinished = [
                st for st in subtasks
                if st.status in ("pending", "waiting", "running", "healing", "verifying")
            ]
            for st in unfinished:
                st.status = "failed"
                st.error_message = st.error_message or "执行被中止（超时/取消/进程退出），未产出结果"
                st.completed_at = st.completed_at or _utcnow_naive()
            if unfinished:
                await db.commit()

            return await _finalize_project(db, task, outcome)
    except BaseException as exc:
        # 这里可能正处在 CancelledError 传播中：清理失败只能记日志，
        # 不能盖掉原始的中止原因。
        logger.warning(f"[ProjectSave] 中止任务 {task_id[:8]} 产物落盘失败: {exc}")
        return {}


async def _finalize_project(db: AsyncSession, task: TaskModel, outcome: str) -> dict:
    """任务结束时收敛项目状态：补写全部产物 + 编译验证 + 状态定档。

    outcome: completed / failed / cancelled
    返回 {"project", "status", "verify", "broken_nodes", "saved"}
    """
    from app.core.sandbox import verify_project

    result: dict = {
        "project": None,
        "status": "",
        "verify": None,
        "broken_nodes": [],
        "saved": 0,
    }
    try:
        subtask_result = await db.execute(select(SubTask).where(SubTask.task_id == task.id))
        subtasks = list(subtask_result.scalars().all())
        planned, node_files = _collect_planned(subtasks)

        completed = [st for st in subtasks if st.status == "completed"]
        failed = [st for st in subtasks if st.status == "failed"]

        if not planned:
            logger.info(f"[ProjectSave] 任务 {task.id[:8]} 没有代码产物，跳过项目收敛")
            return result

        persist = await _persist_planned(db, task, planned, phase="final")
        project = persist["project"]
        if project is None:
            return result
        result["project"] = project
        result["saved"] = len(persist["written"] or [])

        project_dir = PROJECTS_DIR / project.id
        spec = {}
        if isinstance(getattr(task, "dag_definition", None), dict):
            spec = task.dag_definition.get("project") or {}
        skipped_conflicts = list(persist.get("skipped_conflicts") or [])

        # 只有"任务跑完了"才做编译验证：失败任务的半成品本来就不完整，
        # 拿它去编译只会得到一屏必然的错误。
        verify = None
        if outcome == "completed":
            verify = await verify_project(
                project_dir,
                language=spec.get("language") or "",
                entry_points=spec.get("entry_points") or [],
            )
            if skipped_conflicts:
                from app.core.sandbox import StageResult

                verify.stages.append(
                    StageResult(
                        "ownership",
                        False,
                        errors=[
                            f"文件 {item['path']} 被多个节点写入且内容不一致"
                            f"（{', '.join(str(n) for n in item.get('nodes') or [])}），"
                            "已拒绝覆盖写入"
                            for item in skipped_conflicts[:5]
                        ],
                    )
                )
                verify.ok = False
            # 缺件检查：规划里声明"某个节点要产出 app/main.py"，结果谁都没写出来。
            # 这种情况 compileall 是过得去的（少一个文件不报错），沙箱会说"验证通过"，
            # 但项目按规划根本起不来——这正是"能跑"最典型的假阳性。
            # 只把**入口文件**缺失判为失败：其它文件少一个不一定影响启动，
            # 一律判死会把正常项目打成 broken，反而制造新的误报。
            missing, missing_nodes = _missing_entry_files(subtasks, project_dir, spec)
            if missing:
                from app.core.sandbox import StageResult

                verify.stages.append(
                    StageResult(
                        "entry",
                        False,
                        errors=[
                            f"入口文件 {p} 未生成（规划声明要产出，实际文件不存在）"
                            for p in missing[:5]
                        ],
                    )
                )
                verify.ok = False
                result["missing_entries"] = missing
                logger.warning(
                    f"[ProjectSave] 任务 {task.id[:8]} 入口文件未产出: "
                    f"{', '.join(missing[:5])}"
                )
            result["verify"] = verify.to_dict()

            broken_nodes: list[str] = []
            # 缺件的责任节点也要进 broken_nodes，否则"自动修复"只重跑编译出错的
            # 节点，漏掉"该写却没写"的那个，修完还是缺文件。
            for node in missing_nodes:
                if node not in broken_nodes:
                    broken_nodes.append(node)
            # 冲突文件的责任节点同样进 broken_nodes：修复轮按节点重跑，
            # 否则项目会一直 broken 但不知道该修谁。
            for item in skipped_conflicts:
                for node in item.get("nodes") or []:
                    if node not in broken_nodes:
                        broken_nodes.append(node)
            result["conflict_paths"] = [
                item["path"] for item in skipped_conflicts
            ]
            owned = {normalize_rel_path(p): p for p in planned}
            legacy_broken: list[str] = []
            for path in verify.broken_files:
                rel = normalize_rel_path(path)
                slot = planned.get(path) or planned.get(owned.get(rel, ""), {})
                if not slot:
                    # 编译不过、但这次任务没有任何节点声明产出它：多半是上一轮
                    # 留下的坏文件。修复轮只重跑本次任务的节点，永远修不到它，
                    # 对上"怎么修都还是 broken"的用户必须说清楚是哪几个文件。
                    legacy_broken.append(rel or path)
                    continue
                for node in slot.get("nodes", []):
                    if node not in broken_nodes:
                        broken_nodes.append(node)
            result["broken_nodes"] = broken_nodes
            result["legacy_broken"] = legacy_broken
            result["broken_paths"] = verify.broken_files

        if outcome == "completed":
            if verify is None or not verify.ok:
                status = "broken"
            elif (list(getattr(verify, "degraded", None) or [])
                  or not getattr(verify, "verified", True)):
                # 第五种状态：节点全部完成、没有编译错误，但验证有缺口
                # （没做类型检查/没做启动验证/语言不支持）。过去它被写成
                # "ready + 未全验"，用户看到"就绪"就以为全都验过了。
                status = "unverified"
            else:
                status = "ready"
        else:
            # 半成品：有产物就保留，并明确告诉用户"不完整"
            status = "partial"

        project.status = status
        project.status_detail = {
            "outcome": outcome,
            "task_id": task.id,
            "completed_nodes": len(completed),
            "failed_nodes": [
                {
                    "node": str(st.node_id or st.id),
                    "description": (st.description or "")[:80],
                    "error": (st.error_message or "")[:300],
                }
                for st in failed
            ],
            "total_nodes": len(subtasks),
            "saved_files": project.file_count,
            "message": _status_message(status, len(completed), len(subtasks)),
        }
        if result.get("missing_entries"):
            # 说清楚"哪里不完整"：只说"编译未通过"会让人去翻一堆没问题的文件
            project.status_detail["missing_entries"] = result["missing_entries"][:5]
            project.status_detail["message"] += (
                f"；入口文件未生成：{', '.join(result['missing_entries'][:3])}"
            )
        if result.get("conflict_paths"):
            conflicts = list(result["conflict_paths"])
            project.status_detail["conflict_files"] = conflicts[:20]
            project.status_detail["message"] += (
                f"；{len(conflicts)} 个文件被多个节点写入且内容不一致，"
                f"已拒绝覆盖：{', '.join(conflicts[:3])}"
            )
        # 记住"哪些文件/节点编译不过"：broken 项目的修复入口（续跑只重跑这些
        # 节点）靠它定位，否则用户只能整任务重跑。
        if verify is not None:
            project.status_detail["broken_files"] = list(result.get("broken_paths") or [])[:20]
            project.status_detail["broken_nodes"] = list(result.get("broken_nodes") or [])
            degraded = list(getattr(verify, "degraded", None) or [])
            if status == "unverified":
                # 不能一边说"就绪/编译验证通过"一边说"没做类型检查"：结论要
                # 一致。直接沿用沙箱自己的结论（它会区分"编译过了但没验全"
                # 和"压根没验"，例如 Java/Go 这种暂不支持的语言）。
                project.status_detail["verify_degraded"] = (
                    degraded[:5] or ["未完成完整验证（部分检查被跳过）"]
                )
                project.status_detail["message"] = (
                    f"全部 {len(completed)}/{len(subtasks)} 个节点完成，"
                    f"{verify.summary()}"
                )
        legacy_broken = (result.get("legacy_broken") or []) if verify is not None else []
        if legacy_broken:
            project.status_detail["legacy_broken_files"] = legacy_broken[:20]
            project.status_detail["message"] += (
                f"；另有 {len(legacy_broken)} 个历史文件编译不过"
                f"（{', '.join(legacy_broken[:3])}{'…' if len(legacy_broken) > 3 else ''}），"
                "它们不是本次任务的产物，需手动修改或删除"
            )
        if verify is not None:
            project.verify = verify.to_dict()
        elif status == "partial":
            # 半成品没有做编译验证（本来就不完整），旧的验证结论对应的是上一批
            # 文件，留着会让人以为"这份代码验证过了"
            project.verify = {
                "ok": None,
                "stages": [],
                "skipped": "半成品未做编译验证（任务未跑完）",
            }
        await db.commit()

        _write_manifest(
            project_dir,
            {
                "version": 1,
                "project_id": project.id,
                "task_id": task.id,
                "intent_id": task.intent_id,
                "outcome": outcome,
                "status": status,
                "updated_at": _utcnow_naive().isoformat() + "Z",
                "nodes": {
                    str(st.node_id or st.id): {
                        "status": st.status,
                        "description": (st.description or "")[:120],
                        "files": node_files.get(str(st.node_id or st.id), []),
                        "error": (st.error_message or "")[:300] if st.status != "completed" else "",
                    }
                    for st in subtasks
                },
                "verify": (verify.to_dict() if verify is not None else project.verify or {}),
            },
        )

        logger.info(
            f"[ProjectSave] 任务 {task.id[:8]} 收敛为 {status}："
            f"{len(completed)}/{len(subtasks)} 个节点完成，"
            f"{project.file_count} 个文件"
            + (f"，编译验证{'通过' if verify and verify.ok else '未通过'}" if verify else "")
        )
        result["status"] = status
        return result
    except Exception as exc:
        logger.warning(f"[ProjectSave] 项目收敛失败（不影响任务状态）: {exc}")
        try:
            await db.rollback()
        except Exception:
            pass
        return result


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
        await _execute_subtask_isolated(task_id, sid, owner_id)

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


def _status_message(status: str, completed: int, total: int) -> str:
    if status == "ready":
        return f"全部 {total} 个节点完成，编译验证通过"
    if status == "unverified":
        return f"全部 {total} 个节点完成，但没有完成完整验证（详见验证结论）"
    if status == "broken":
        return f"{completed}/{total} 个节点完成，但编译验证未通过"
    if status == "partial":
        return f"半成品：{completed}/{total} 个节点完成，已完成的代码已保留"
    return f"生成中：{completed}/{total} 个节点完成"


async def _save_code_to_project(db: AsyncSession, task: TaskModel):
    """兼容入口：把当前任务所有已完成节点的产物一次性落盘。

    保留这个名字是因为它是"项目级落盘"的稳定语义入口（任务结束、测试、
    手工修复都用它）；实际写盘与状态维护都在 _persist_planned 里。
    """
    subtask_result = await db.execute(select(SubTask).where(SubTask.task_id == task.id))
    subtasks = list(subtask_result.scalars().all())
    planned, _ = _collect_planned(subtasks)
    if not planned:
        logger.info(f"[ProjectSave] 任务 {task.id[:8]} 没有代码产物，跳过落盘")
        return
    await _persist_planned(db, task, planned, phase="final")

    # 项目级一致性校验：跨文件 import 是否都能落到真实文件上。
    # 编译验证（sandbox）比它更严格，这里只保留轻量静态检查用于日志。
    spec = {}
    if isinstance(getattr(task, "dag_definition", None), dict):
        spec = task.dag_definition.get("project") or {}
    report = validate_project_files(
        {rel: slot["content"] for rel, slot in planned.items()},
        language=spec.get("language") or "python",
        entry_points=spec.get("entry_points") or [],
    )
    for item in report["errors"][:10]:
        logger.warning(f"[ProjectSave] 项目校验: {item}")
    for item in report["warnings"][:10]:
        logger.warning(f"[ProjectSave] 项目校验: {item}")


async def _run_with_cancel(coro, task_id: str, poll_interval: float = 2.0):
    """执行协程并轮询取消信号；取消时中断协程（含正在进行的 Agent HTTP 调用）。

    同时负责续期任务执行心跳：子任务可能连续跑几分钟（Agent/LLM 调用），
    期间没有其它地方写心跳，若不在这里续期会被看门狗误判为孤儿任务。
    """
    waiter = asyncio.create_task(coro)
    last_heartbeat = 0.0
    try:
        while True:
            now = time.monotonic()
            if now - last_heartbeat >= 30:
                await touch_task_heartbeat(task_id)
                last_heartbeat = now
            done, _ = await asyncio.wait({waiter}, timeout=poll_interval)
            if waiter in done:
                return waiter.result()
            if await check_cancellation(task_id):
                waiter.cancel()
                try:
                    await waiter
                except BaseException:
                    pass
                raise TaskCancelledError(f"任务 {task_id} 已被取消")
    finally:
        if not waiter.done():
            waiter.cancel()
            try:
                await waiter
            except BaseException:
                pass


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


async def stream_via_agent(
    client: "httpx.AsyncClient",
    endpoint: str,
    headers: dict,
    envelope: dict,
    *,
    task_id: str = "",
    subtask_id: str = "",
) -> dict | None:
    """流式调用 Agent 的 /task/stream（SSE），边收增量边转发到 WS。

    - 端点不存在（404/405，旧版 Agent）→ 返回 None，调用方回退普通 /task；
    - 收到 result 事件 → 返回完整 INFORM 信封（与 /task 返回体一致）；
    - 收到 error 事件 → 返回 REJECT 信封，交给调用方做与 /task 相同的信封解析；
    - 其他 HTTP 错误 → 抛异常，由调用方按 Agent 不可用路径处理。
    delta 增量经 Redis 发布到 iacp:subtask:stream，供 WS 订阅者实时展示；
    增量只用于前端进度展示，不参与结果判定。
    """
    from app.core.redis_client import publish_subtask_stream

    url = endpoint.rstrip("/") + "/task/stream"
    # 流式响应同样要设上限：恶意/异常 Agent 可以持续发 data: 行而不发空行，
    # data_lines 会无限增长直至打爆 worker 内存；即使正常分事件，无限 delta
    # 也会把 Redis 发布通道刷满。口径与 /task 回包一致（8MB）。
    streamed_bytes = 0
    async with client.stream("POST", url, json=envelope, headers=headers) as resp:
        if resp.status_code in (404, 405):
            return None
        resp.raise_for_status()
        event = ""
        data_lines: list[str] = []
        async for line in resp.aiter_lines():
            streamed_bytes += len(line) + 1
            if streamed_bytes > _MAX_AGENT_RESPONSE_BYTES:
                raise ValueError(
                    f"Agent 流式响应超过 "
                    f"{_MAX_AGENT_RESPONSE_BYTES // (1024 * 1024)}MB，已中止"
                )
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
            elif not line.strip():
                # 空行 = SSE 事件结束
                if data_lines:
                    payload = "".join(data_lines)
                    if event == "delta":
                        try:
                            text = json.loads(payload).get("text", "")
                        except Exception:
                            text = payload
                        if text:
                            await publish_subtask_stream(task_id, subtask_id, text)
                    elif event in ("result", "error"):
                        return json.loads(payload)
                event, data_lines = "", []
        return None


async def _execute_subtask(db: AsyncSession, subtask: SubTask, all_subtasks: dict, owner_id: str = ""):
    now = _utcnow_naive()
    # 取消时可能需要回滚会话，先缓存基本字段，避免回滚后触发异步惰性加载
    subtask_id = subtask.id
    task_id = subtask.task_id
    node_id = subtask.node_id or ""
    bound_agent_id = subtask.agent_id
    subtask_desc = subtask.description or ""

    # 子任务开始前检查取消信号
    if await check_cancellation(subtask.task_id):
        await db.execute(
            update(SubTask)
            .where(SubTask.id == subtask_id)
            .where(SubTask.status.in_(("pending", "waiting", "running")))
            .values(status="cancelled", completed_at=now)
        )
        await db.commit()
        await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
        return

    # waiting → running：用条件更新而不是 ORM 赋值。
    # cancel 端点与执行引擎是不同 session（多 worker 下甚至是不同进程），
    # 无条件赋值会把刚写入的 cancelled 覆盖回 running，导致取消后子任务
    # 继续执行并最终变成 completed。
    started = await db.execute(
        update(SubTask)
        .where(SubTask.id == subtask_id)
        .where(SubTask.status.in_(("pending", "waiting")))
        .values(status="running", started_at=now),
        execution_options={"synchronize_session": "fetch"},
    )
    await db.commit()
    if started.rowcount == 0:
        await db.refresh(subtask)
        logger.info(
            f"[SubTask] {subtask_id[:8]} 状态已变为 {subtask.status}，跳过执行"
        )
        await publish_subtask_status(task_id, subtask_id, subtask.status)
        return
    await publish_subtask_status(subtask.task_id, subtask.id, "running")

    agent_result = await db.execute(
        select(Agent).where(Agent.id == subtask.agent_id)
    )
    agent = agent_result.scalar_one_or_none()
    # Agent 未匹配时回退到 DAG 节点声明的 agent_type，
    # 不能用 node_id 代替（否则 test/doc 节点会拿到 code_agent 的提示词与校验规则）
    agent_type = (
        agent.type if agent
        else (subtask.input_data or {}).get("agent_type")
        or "code_agent"
    )
    agent_endpoint = agent.endpoint if agent else None

    # 档位随信封下发（IoA content 追加字段，协议与响应结构不变）：
    # Agent 服务据此判断是否启用 Pro 专属子流程（如 Doc Agent 的 CrewAI 流水线）
    _task_row = await db.get(TaskModel, subtask.task_id)
    runtime_profile = getattr(_task_row, "runtime_profile", None) or "flash"

    # 模型调用统一走后端代理：不再把厂商密钥随信封下发。后端签发短期任务
    # 令牌，Agent 凭它调用 /api/v1/llm/chat，由后端解密已注册模型并完成调用；
    # Agent 进程、HTTP 传输和日志里都不会出现 api_key。未注册模型时保持原
    # 行为（Agent 读取本地 .env），兼容纯本地开发。
    _pro_llm_proxy: dict | None = None
    _llm_agent_id = subtask.agent_id or (agent.id if agent else "")
    try:
        # 与代理侧保持同一口径：优先用执行该子任务的 Agent 自己的模型配置，
        # 取不到才回退到默认（第一个可用）配置；否则下发给 Agent 的 model 名
        # 与代理实际调用的模型会不一致。
        _cfg = (
            await resolve_agent_config_by_id(
                db, _llm_agent_id, owner_id=owner_id or None
            )
            if _llm_agent_id
            else None
        )
        if _cfg is None:
            # 严格按任务归属取配置：绝不回落到别的用户的智能体密钥
            _cfg = await resolve_registered_agent_config(db, owner_id=owner_id or None)
    except Exception as exc:  # noqa: BLE001 - 未注册模型时由 Agent 本地配置兜底
        logger.warning(f"[LLM] 解析前端注册模型配置失败: {exc}")
        _cfg = None
    if _cfg is not None:
        from app.api.v1.llm_proxy import create_agent_llm_token

        _pro_llm_proxy = {
            "token": create_agent_llm_token(
                subtask.task_id,
                _llm_agent_id,
                settings.agent_llm_proxy_token_ttl,
            ),
            "model": _cfg.model,
            "provider": _cfg.provider,
        }

    # 标记 Agent 为 BUSY（执行中）
    if agent and agent_endpoint and subtask.agent_id:
        await set_agent_busy(db, subtask.agent_id)
        logger.info(f"[AgentStatus] {agent.name}({agent.id[:8]}) → BUSY")

    async def _release_busy_agent():
        """取消等提前退出路径恢复 Agent 在线状态，避免永久卡在 BUSY。

        取消端点只写 Redis 信号并改 subtask 状态，不碰 Agent；若不在此恢复，
        执行引擎检测到取消后直接 return，Agent 会永远停在 busy，影响前端展示与调度。
        """
        if bound_agent_id:
            try:
                await set_agent_online(db, bound_agent_id)
                logger.info(f"[AgentStatus] {bound_agent_id[:8]} → ONLINE（提前退出恢复）")
            except Exception as ae:
                logger.warning(f"[AgentStatus] 恢复 Agent {bound_agent_id[:8]} 在线状态失败: {ae}")

    _input = subtask.input_data or {}
    # 本节点要写的文件若已存在于项目目录（增量修改），把现状取回来一起注入，
    # 否则模型会凭空重写、把已有实现覆盖掉。
    _own_files = [
        rel
        for rel in (normalize_rel_path(f) for f in (_input.get("files") or []) if isinstance(f, str))
        if rel
    ]
    _existing = await _load_existing_project_files(db, subtask.task_id, _own_files)
    # 修复重试：磁盘上那份是自己刚生成、且编译不过的版本。再把它作为"现有实现"
    # 注入，模型只会照着坏代码改表面；清空后让它按错误提示重新生成。
    _repair_hint = str(_input.get("_repair_hint") or "").strip()
    if _repair_hint:
        _existing = {}
    # 清单里排除本节点要重写的文件：它们的现状已在 _existing 里给了全文
    _inventory = [p for p in await _project_inventory(db, subtask.task_id) if p not in set(_own_files)]
    context = _build_context(subtask, all_subtasks, existing=_existing, inventory=_inventory)
    if _repair_hint:
        context = (
            "⚠️ 本节点上次产出未通过编译验证，本次必须修正以下错误"
            "（不要重复同样的写法）：\n"
            f"{_repair_hint}\n\n" + context
        )

    # 按当前子任务的 agent_type 加载已启用技能，随 IoA 信封下发给 Agent 并注入其 system prompt。
    # query 里带上任务原文（input_data.task）：用户在需求里写的 @技能名 就是在这里被识别，
    # 子任务描述由 LLM 生成、不含触发词，所以必须把原文一起传进来。
    skills_prompt = await get_skills_system_prompt(
        db,
        agent_type=agent_type,
        query=f"{subtask.description}\n{_input.get('task', '')}",
    )

    async def _dispatch_to_agent(
        agent_id: str, atype: str, attempt: int,
        preloaded_agent=None, log_messages: bool = True,
    ) -> dict:
        """向指定 Agent 发送 IoA REQUEST 并解析响应。

        preloaded_agent / log_messages 供并行竞速使用：竞速时多个协程共享
        同一个 AsyncSession，不能各自查库/写 messages；因此 Agent 对象预先取好，
        协议日志在竞速路径关闭，只保留最终结果。
        """
        # 查找 Agent 端点
        if preloaded_agent is not None:
            ag = preloaded_agent
        else:
            ag_result = await db.execute(select(Agent).where(Agent.id == agent_id))
            ag = ag_result.scalar_one_or_none()
        if not ag or not ag.endpoint:
            raise _AgentUnavailableError(f"Agent {agent_id[:8]} has no endpoint")

        # 重试前先取消上一次可能仍在跑的 LLM 调用，避免新旧请求并发占用 Agent
        if attempt > 0:
            await _cancel_agent_task(ag, subtask.task_id)

        # 自适应参数调整（用于附带 hint 到请求中）
        adaptive = AdaptiveParams.for_attempt(attempt)

        # 方案 8.4 Agent 调用契约：执行标识与幂等键随请求下发，
        # Agent 侧日志与结果可回链到 execution_id + node_id + invocation_seq。
        _exec_id = getattr(_task_row, "execution_id", None) or ""
        _trace = getattr(_task_row, "trace_id", None) or ""
        _invocation_seq = attempt + 1  # 业务性调用序号：首次为 1，重试递增
        _node_key = node_id or subtask_id

        # 模型凭据只下发给 Pro 档的可信 Agent 端点；Flash 不携带任何密钥。
        _content = {
            "description": subtask.description,
            "task_context": subtask.input_data.get("task", ""),
            "language": subtask.input_data.get("language", "python"),
            "framework": subtask.input_data.get("framework", ""),
            "priority": int(getattr(subtask, "priority", 3) or 3),
            "acceptance": list(
                getattr(subtask, "acceptance", None)
                or (subtask.input_data or {}).get("acceptance")
                or []
            ),
            "context": context,
            "runtime_profile": runtime_profile,
            "execution_id": _exec_id,
            "node_id": node_id or subtask_id,
            "invocation_seq": _invocation_seq,
            "idempotency_key": f"{_exec_id}:{_node_key}:{_invocation_seq}",
            "trace_id": _trace,
            "_attempt": attempt,
            "_adaptive": adaptive,
            "_skills": skills_prompt,
        }
        if _pro_llm_proxy is not None:
            _content["model_proxy"] = _pro_llm_proxy
            # 代理模式下 CrewAI 照样能跑：Agent 拿令牌调后端的 OpenAI 兼容端点
            # （/api/v1/llm/v1/chat/completions），厂商密钥不出后端。
            # 之前这里写死 False，等于把 Doc Agent 的多阶段流水线整段关掉。
            _content["pro_crewai_enabled"] = settings.pro_crewai_enabled
        envelope = create_envelope(
            sender_id=ORCHESTRATOR_ID,
            receiver_id=agent_id,
            session_id=subtask.task_id,
            performative=Performative.REQUEST,
            content=_content,
        )

        # 信封里带着技能文本（可达上万字符），落库时只留体积标记：
        # messages 是协议审计日志，不该为每个 REQUEST 存一份整库技能/密钥
        log_envelope = dict(envelope)
        log_content = dict(envelope.get("content") or {})
        if log_content.get("_skills"):
            log_content["_skills"] = f"<{len(skills_prompt)} chars，已省略>"
        if log_content.get("model_proxy"):
            log_content["model_proxy"] = "<已省略>"
        log_envelope["content"] = log_content
        if log_messages:
            _record_message_sync(db, log_envelope)
            logger.info(
                f"[MsgLog] {ORCHESTRATOR_ID} → {agent_id[:8]} REQUEST"
                f" (attempt={attempt}, profile={runtime_profile},"
                f" execution={_exec_id[:12]}, node={_node_key},"
                f" seq={_invocation_seq}, trace={_trace[:16]})"
            )

        async with httpx.AsyncClient(timeout=settings.execution_timeout) as client:
            url = ag.endpoint.rstrip("/") + "/task"
            headers = {}
            # 优先使用该 Agent 的专属令牌（自注册时下发），否则回退共享令牌
            task_token = ""
            if getattr(ag, "auth_token_enc", ""):
                try:
                    from app.schemas.agent import decrypt_api_key

                    task_token = decrypt_api_key(ag.auth_token_enc)
                except Exception as e:
                    logger.warning(f"[IoA] 解密 Agent {agent_id[:8]} 专属令牌失败: {e}")
            task_token = task_token or settings.agent_task_token or settings.agent_token
            if task_token:
                headers["X-Agent-Token"] = task_token

            # 流式路径：Agent 支持 /task/stream 时边生成边推增量到 WS；
            # 端点不存在（404/405，旧版 Agent）时回退普通 /task。
            data = None
            if settings.agent_stream_enabled:
                data = await stream_via_agent(
                    client, ag.endpoint, headers, envelope,
                    task_id=subtask.task_id, subtask_id=subtask.id,
                )
            if data is None:
                resp = await client.post(url, json=envelope, headers=headers)
                resp.raise_for_status()
                data = await _read_response_json(resp)

        # 校验响应信封结构
        try:
            validate_envelope(data)
        except Exception as e:
            logger.warning(f"[IoA] Agent {agent_id[:8]} 响应信封无效: {e}")
            raise _AgentUnavailableError(f"invalid envelope from {agent_id[:8]}: {e}")

        if log_messages:
            _record_message_sync(db, data, in_reply_to=envelope["msg_id"])
            logger.info(
                f"[MsgLog] {agent_id[:8]} → {ORCHESTRATOR_ID} {data.get('performative', '?')}"
            )

        performative = data.get("performative", "")
        if performative == "INFORM":
            content = data.get("content", {})
            result = content.get("result", content)
            if isinstance(result, dict):
                return result
            return {"code": str(result)}
        elif performative == "REJECT":
            error = data.get("content", {}).get("error", "agent rejected")
            raise _AgentUnavailableError(f"agent rejected: {error}")
        else:
            return data.get("content", data)

    async def _llm_fallback(atype: str, attempt: int) -> dict:
        """LLM 兜底生成，带自适应参数调整。

        模型配置完全来自 Agent 注册信息（api_key/model/api_format）。
        无可用 Agent 时从数据库查找任意已注册 Agent 兜底。
        """
        adaptive = AdaptiveParams.for_attempt(attempt)

        # 提取语言约束
        language = subtask.input_data.get("language", "python")
        framework = subtask.input_data.get("framework", "")

        # 用 render_prompt 而不是 str.format：模板里有 JSON 示例（{ "name": ... }），
        # format 会把它当占位符抛 KeyError，导致代码节点的 LLM 兜底永远失败。
        prompt = build_agent_prompt(
            agent_type=atype,
            description=subtask.description,
            task_context=subtask.input_data.get("task", ""),
            language=language,
            framework=framework,
            context=context,
        )
        acceptance = list(
            getattr(subtask, "acceptance", None)
            or (subtask.input_data or {}).get("acceptance")
            or []
        )
        if acceptance:
            prompt += "\n\n【验收条件（完成前逐条自检）】\n" + "\n".join(
                f"- {item}" for item in acceptance
            )
        prompt = AdaptiveParams.simplify_prompt(prompt, attempt)

        _skills = skills_prompt

        # ── 从 Agent 注册信息获取模型配置 ────────────────
        agent_config = resolve_model_config(agent) if agent else None
        if agent_config is None:
            # 兜底：只找任务所属用户自己的智能体配置（看不到就用环境变量/报错）
            try:
                agent_config = await resolve_first_agent_config(
                    db, owner_id=owner_id or None
                )
            except RuntimeError as e:
                logger.error(f"[LLMFallback] {e}")
                raise

        messages = [
            {"role": "system", "content": _skills + "\n" + prompt if _skills else prompt},
            {"role": "user", "content": f"请执行: {subtask.description}"},
        ]
        raw = await chat_completion_with_config(
            agent_config,
            messages,
            temperature=adaptive["temperature"],
        )

        llm_req_id = str(uuid.uuid4())
        _record_message_sync(db, {
            "msg_id": llm_req_id,
            "session_id": subtask.task_id,
            "sender_id": ORCHESTRATOR_ID,
            "receiver_id": f"llm:{atype}",
            "performative": "REQUEST",
            "content": {
                "system_prompt": prompt[:1000],
                "user_message": messages[1]["content"],
                "temperature": adaptive["temperature"],
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        _record_message_sync(db, {
            "msg_id": str(uuid.uuid4()),
            "session_id": subtask.task_id,
            "sender_id": f"llm:{atype}",
            "receiver_id": ORCHESTRATOR_ID,
            "performative": "INFORM",
            "content": {"raw_response": raw[:2000]},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, in_reply_to=llm_req_id)
        logger.info(
            f"[MsgLog] {ORCHESTRATOR_ID} → LLM({atype}) "
            f"temp={adaptive['temperature']}"
        )

        return _parse_output(raw, atype, fallback_language=language)

    async def _on_self_healing_attempt(ctx: AttemptContext, exc: Exception | None):
        if exc:
            # 自愈重试中 → healing（条件更新，取消写入的 cancelled 优先级更高）
            moved = await _set_subtask_state(
                db, subtask.id, ("running", "healing", "verifying"), "healing"
            )
            if moved:
                await publish_subtask_status(subtask.task_id, subtask.id, "healing")
            subtask.error_message = (
                f"自愈第 {ctx.attempt + 1} 次尝试失败 (agent={ctx.agent_id[:8] if ctx.agent_id else 'llm'}, "
                f"degraded={ctx.is_degraded}): {exc}"
            )
        else:
            subtask.error_message = (
                f"自愈成功: agent={ctx.agent_id[:8] if ctx.agent_id else 'llm'}, "
                f"attempt={ctx.attempt}, degraded={ctx.is_degraded}"
            )
        await db.commit()

    try:
        # 可选并行竞速：同类型多个在线 Agent 同时执行，校验后择优。
        # 默认关闭（AGENT_RACE_ENABLED=false），避免成本与耗时翻倍。
        race_result = None
        if settings.agent_race_enabled:
            try:
                race_agents = (await db.execute(
                    select(Agent).where(
                        Agent.type == agent_type,
                        Agent.status.in_(["online", "busy"]),
                    )
                )).scalars().all()
                race_agents = [
                    a for a in race_agents if a.endpoint
                ][: max(2, settings.agent_race_candidates)]
                if len(race_agents) >= 2:
                    from app.core.agent_race import run_race

                    async def _race_validate(_aid, _output):
                        return await validate_execution_result(agent_type, _output)

                    race_result = await run_race(
                        [a.id for a in race_agents],
                        lambda aid: _dispatch_to_agent(
                            aid, agent_type, 0,
                            preloaded_agent=next(a for a in race_agents if a.id == aid),
                            log_messages=False,
                        ),
                        _race_validate,
                        min_agree=settings.agent_race_min_agree,
                        timeout=settings.execution_timeout,
                    )
                    logger.info(
                        f"[Race] {agent_type}: {race_result.passed_count}/{len(race_agents)} 通过，"
                        f"winner={race_result.winner_id[:8]} conflict={race_result.conflict}"
                    )
                    # 文件级冲突留痕：胜出者内容保留，冲突事件入库供人工裁决
                    if race_result.file_conflicts:
                        from app.models.race_conflict import RaceConflict

                        for conflict in race_result.file_conflicts:
                            db.add(RaceConflict(
                                task_id=subtask.task_id,
                                subtask_id=subtask.id,
                                agent_type=agent_type,
                                path=conflict.get("path", "")[:400],
                                winner_agent_id=conflict.get("winner_agent_id", ""),
                                other_agent_id=conflict.get("other_agent_id", ""),
                                resolution=conflict.get("resolution", "winner"),
                                detail={"candidates": [a.id for a in race_agents]},
                            ))
                        await db.commit()
            except Exception as race_exc:
                logger.warning(f"[Race] 竞速失败，回退串行自愈链路: {race_exc}")
                race_result = None

        if race_result is not None:
            output = race_result.output
        else:
            # 轮询取消信号，使取消能够中断正在进行的 Agent / LLM 调用
            output = await _run_with_cancel(
                self_healing_execute(
                    primary_agent_id=subtask.agent_id,
                    agent_type=agent_type,
                    db=db,
                    execute_with_agent=_dispatch_to_agent,
                    execute_llm_fallback=_llm_fallback,
                    on_attempt=_on_self_healing_attempt,
                    query_text=subtask.description or "",
                    task_id=subtask.task_id,
                ),
                subtask.task_id,
            )

        # 自愈执行完成后再次检查取消信号
        if await check_cancellation(subtask.task_id):
            subtask.status = "cancelled"
            await db.commit()
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # running/healing → verifying（条件更新：取消可能已抢先把本子任务置为 cancelled）
        if not await _set_subtask_state(
            db, subtask.id, ("running", "healing", "verifying"), "verifying"
        ):
            await db.refresh(subtask)
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return
        await publish_subtask_status(subtask.task_id, subtask.id, "verifying")

        # 校验执行结果 (全量三层校验，包含结构/类型/内容+warnings)
        validation = await validate_execution_result(agent_type, output)
        if not validation.passed:
            raise ValueError(f"输出校验失败: {'; '.join(validation.errors)}")

        # 校验警告写入 subtask 输出和日志
        if validation.warnings:
            logger.warning(
                f"[Validator] {agent_type} 输出校验 warning(s): {validation.warnings}"
            )
            output["_validation_warnings"] = validation.warnings

        # 索引前再次检查取消信号（避免浪费 RAG 资源）
        if await check_cancellation(subtask.task_id):
            await db.refresh(subtask)
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return

        # 原子写终态：若 cancel 端点已抢先把本子任务置为 cancelled，这里不覆盖。
        # 必须在 ingest 之前落库，确保取消判定基于最新状态。
        finished = await _finish_subtask(
            db, subtask, "completed",
            output_data=output,
            completed_at=_utcnow_naive(),
        )
        if not finished:
            await _release_busy_agent()
            await publish_subtask_status(subtask.task_id, subtask.id, "cancelled")
            return
        from app.core.agent_metrics import record_attempt

        if subtask.agent_id:
            await record_attempt(subtask.agent_id, True)
        logger.info(
            f"[SubTask] {subtask.description[:30]}... "
            f"pending→waiting→running→{'healing→' if subtask.error_message and '自愈' in (subtask.error_message or '') else ''}"
            f"verifying→completed"
        )

        # 节点完成即落盘：后面任何节点挂掉都不该把这一份带走（部分落盘）。
        # 独立会话 + 内部吞异常：落盘失败不能反过来把已完成的节点判失败。
        await _flush_subtask_output(subtask.task_id, subtask.id)

        # 执行成功 → 产物写入 RAG 证据层（找依据，后续由 LLMWiki/Ontology 整理与对齐）。
        # 后台执行：模型冷启动要十几秒甚至更久，同步等待会把整条任务链卡在 running。
        _schedule_evidence_index(
            agent_type=agent_type,
            description=subtask.description,
            output=output,
            task_id=subtask.task_id,
            owner_id=owner_id,
            node_id=node_id,
        )
        await publish_subtask_status(
            subtask.task_id, subtask.id, "completed",
            extra={"agent_type": agent_type},
        )
        # 恢复 Agent 为 ONLINE
        if agent and subtask.agent_id:
            await set_agent_online(db, subtask.agent_id)
    except TaskCancelledError:
        # 等待中的 Agent/LLM 调用可能刚被中断，当前会话状态不可靠，使用独立会话落库
        try:
            await db.rollback()
        except Exception:
            pass
        from app.db import async_session

        async with async_session() as session:
            st = (
                await session.execute(select(SubTask).where(SubTask.id == subtask_id))
            ).scalar_one_or_none()
            if st:
                st.status = "cancelled"
                await session.commit()
            if bound_agent_id:
                await set_agent_online(session, bound_agent_id)
        await publish_subtask_status(task_id, subtask_id, "cancelled")
        logger.info(f"[SubTask] {subtask_desc[:30]}... 被取消")
        return
    except Exception as e:
        failed_reason = (
            subtask.error_message + f" | 最终失败: {e}"
            if subtask.error_message
            else str(e)
        )
        # 同样用条件更新，避免失败状态覆盖 cancel 端点写入的 cancelled
        failed_ok = await _finish_subtask(
            db, subtask, "failed", error_message=failed_reason,
        )
        if failed_ok:
            await publish_subtask_status(
                subtask.task_id, subtask.id, "failed",
                extra={"error": failed_reason},
            )
        from app.core.agent_metrics import record_attempt

        if subtask.agent_id:
            await record_attempt(subtask.agent_id, False)
        # 标记 Agent 为 ERROR
        if agent and subtask.agent_id:
            await set_agent_error(db, subtask.agent_id, reason=str(e))
            logger.error(f"[AgentStatus] {agent.name}({agent.id[:8]}) → ERROR: {e}")
    else:
        # completed 分支已在 _finish_subtask 内 commit；其它路径统一在此提交
        await db.commit()


class _AgentUnavailableError(Exception):
    """智能体不可达异常，触发重试或 LLM 兜底。"""
    pass


from app.core.context_builder import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    AGENT_CONTEXT_MAX_CHARS,
    _build_context,
)
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)


def _record_message_sync(
    db: AsyncSession,
    envelope: dict,
    in_reply_to: str | None = None,
) -> None:
    """将 IoA 协议信封持久化到 messages 表（同步写入，调用方自行 commit）。

    对齐 Message 模型的字段映射:
    - envelope 的 msg_id / session_id / sender_id / receiver_id /
      performative / content / timestamp / in_reply_to
    """
    msg = Message(
        id=str(uuid.uuid4()),
        msg_id=envelope.get("msg_id", ""),
        session_id=envelope.get("session_id", ""),
        sender_id=envelope.get("sender_id", ""),
        receiver_id=envelope.get("receiver_id", ""),
        performative=envelope.get("performative", ""),
        content=redact_sensitive(envelope.get("content", {})),
        in_reply_to=in_reply_to or envelope.get("in_reply_to"),
        timestamp=_utcnow_naive(),
    )
    db.add(msg)
