"""`execution_engine` 的 lifecycle 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import asyncio

from loguru import logger
from sqlalchemy import select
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
from app.core.observability import log_swallowed
from app.core.output_parsing import (  # noqa: E402, F401 — 兼容历史导入面，定义已下沉
    FILE_MARKER_PREFIXES,
    LANG_EXT,
    _file_marker_from_text,
    _json_output,
    _parse_output,
)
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
from app.core.task_orchestrator import topological_levels
from app.core.team_formation import (
    TEAM_MODE_IOA,
    team_mode_of_task,
)
from app.core.time_utils import utcnow
from app.models.task import SubTask
from app.models.task import Task as TaskModel
from app.schemas.task import DAGNode

from . import failures, repair, subtask


async def _negotiate_team_for_level(
    db: AsyncSession,
    task: TaskModel,
    level_index: int,
    level_subtasks: list,
    owner_id: str,
    team_mode: str | None = None,
) -> None:
    """任务固化为 im_group 时，本层执行前在群内协商分工并改绑节点。

    模式来自任务创建时固化的 dag_definition["team"]["mode"]（对照实验组），
    不在执行期读全局 TEAM_MODE——否则改一次实验配置会把主线任务也切走。
    认领全部来自 Agent 自己的发言，未被认领的节点由协商引擎回退到集中式授标。
    协商本身出任何异常都保留原有（创建任务时的）绑定，任务不因协商故障失败。
    只作用于 Flash 执行面的分层循环；Pro 由 LangGraph 逐节点调度，不经过这里。
    """
    if (team_mode or team_mode_of_task(task)) != TEAM_MODE_IOA:
        return
    from app.core.group_negotiation import negotiate_level

    try:
        await negotiate_level(db, task, level_index, level_subtasks, owner_id=owner_id)
    except Exception as exc:  # noqa: BLE001 - 协商是增强能力，不能拖垮任务执行
        logger.warning(f"[Group] 第 {level_index} 层协商异常，保留原授标绑定: {exc}")
        await db.rollback()
        # 回滚会让 ORM 对象过期；异步会话下惰性刷新会抛 MissingGreenlet，显式刷新
        for st in level_subtasks:
            await db.refresh(st)
        await db.refresh(task)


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
            # 组织在途任务配额：绕过 API 直接投递（恢复/补偿/运维脚本）也不能突破。
            # 排除当前任务本身：preclaimed 时它已经是 running，不能被自己占满而拒掉。
            from app.services import organization_service

            try:
                await organization_service.assert_task_capacity(
                    db, owner_id, exclude_task_id=task_id
                )
            except organization_service.TaskQuotaExceeded as exc:
                logger.warning(f"任务 {task_id} 因组织配额拒绝启动: {exc}")
                task.status = "failed"
                await db.commit()
                await publish_task_status(task_id, "failed")
                return {"error": str(exc)}
            # 分工模式以任务创建时的固化为准：central 主线不建群，
            # im_group 仅在实验任务上启用，不受之后全局配置变更影响。
            team_mode = team_mode_of_task(task)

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

                for level_index, level in enumerate(levels):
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
                    # 对照实验组：任务固化为 im_group 时，先在群内协商本层分工
                    await _negotiate_team_for_level(
                        db, task, level_index, level_tasks, owner_id, team_mode
                    )

                    for st in level_tasks:
                        if st.status == "pending":
                            st.status = "waiting"
                            await publish_subtask_status(st.task_id, st.id, "waiting")
                    await db.commit()

                    # 每个子任务独立 session，避免 AsyncSession 并发 IllegalStateChange
                    await asyncio.gather(*[
                        subtask._execute_subtask_isolated(task_id, st.id, owner_id) for st in level_tasks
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
                                st.completed_at = utcnow()
                                await publish_subtask_status(st.task_id, st.id, "cancelled")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        await failures._notify_terminal(db, task, "cancelled")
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
                            st.completed_at = utcnow()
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
                                st.completed_at = utcnow()
                                await publish_subtask_status(st.task_id, st.id, "cancelled")
                        task.status = "cancelled"
                        await db.commit()
                        await publish_task_status(task_id, "cancelled")
                        await failures._notify_terminal(db, task, "cancelled")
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
                            repaired = await repair._repair_broken_nodes(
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
                        except Exception as exc:  # pragma: no cover - 回滚失败属双故障
                            log_swallowed(
                                __name__, "execute_task", exc, level="warning"
                            )  # pragma: no cover

                final_status = task.status
                await publish_task_status(task_id, final_status)
                await failures._notify_terminal(db, task, final_status)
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
                    except BaseException as exc:
                        log_swallowed(__name__, "execute_task", exc, level="debug")
                    await _settle_aborted_project(task_id)
                if team_mode == TEAM_MODE_IOA:
                    from app.core.group_negotiation import close_task_group

                    await close_task_group(task_id)
                await release_lock(f"task:exec:{task_id}", lock_token)
                await clear_cancellation(task_id)
                await clear_task_heartbeat(task_id)
    except Exception as e:
        logger.exception(f"任务 {task_id} 执行异常，已标记 failed")
        await failures._fail_task(task_id, f"{type(e).__name__}: {e}")
        # 项目收敛已由上面的 finally 完成（独立会话），这里只补任务/子任务/Agent
        # 的终态，避免重复跑一遍落盘与编译验证。
        return {"error": str(e)}
