import asyncio
import copy

from fastapi import HTTPException
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.task_orchestrator import build_dag, validate_dag
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.task import SubTask
from app.models.task import Task as TaskModel


async def create_task_from_intent(
    db: AsyncSession,
    intent_id: str,
    owner_id: str | None = None,
    runtime_profile: str = "flash",
) -> TaskModel:
    from app.core.execution_router import engine_version_for, new_trace_id, normalize_profile

    profile = normalize_profile(runtime_profile)
    result = await db.execute(select(Intent).where(Intent.id == intent_id))
    intent = result.scalar_one_or_none()
    if not intent:
        raise HTTPException(status_code=404, detail=f"意图 {intent_id} 不存在")
    if not intent.parsed:
        raise HTTPException(status_code=400, detail="意图尚未成功解析，无法创建任务")
    if intent.parsed.get("error"):
        raise HTTPException(
            status_code=400,
            detail=f"意图解析失败: {intent.parsed['error']}",
        )

    subtasks_def = intent.parsed.get("subtasks", [])
    if not subtasks_def:
        raise HTTPException(status_code=400, detail="意图未生成任何子任务，无法创建任务")

    # 按 agent_type 分组获取 Agent，只考虑在线/忙碌的实例
    agents_result = await db.execute(
        select(Agent).where(Agent.status.in_(["online", "busy"]))
    )
    all_agents = agents_result.scalars().all()
    agents_by_type: dict[str, list[Agent]] = {}
    for a in all_agents:
        agents_by_type.setdefault(a.type, []).append(a)

    # 若规划智能体在线，则在 DAG 最前面插入规划节点，
    # 所有原根节点依赖它，规划结果会通过依赖上下文传给后续 Agent。
    subtasks_def = _prepend_plan_node(
        copy.deepcopy(subtasks_def),
        intent.user_input,
        bool(agents_by_type.get("plan_agent")),
    )

    dag = build_dag(subtasks_def, project=intent.parsed.get("project_spec") or {})

    # DAG 结构校验：检查依赖完整性 + 无环
    if not validate_dag(dag):
        raise HTTPException(status_code=400, detail="意图生成的 DAG 依赖不合法（存在环或悬空依赖）")

    dag_dict = dag.model_dump()

    task = TaskModel(
        intent_id=intent_id,
        owner_id=owner_id if owner_id is not None else intent.owner_id,
        dag_definition=dag_dict,
        status="pending",
        runtime_profile=profile,
        engine_version=engine_version_for(profile),
        state_version=0,
        trace_id=new_trace_id(),
    )
    db.add(task)
    # 只 flush 拿 task.id，不提交：Task 与 SubTask 必须在同一事务里落库。
    # 之前先 commit Task 再逐条插子任务，中途异常会留下"没有子任务的任务"，
    # 前端看到一条永远无法执行的空任务。
    await db.flush()

    for node in dag.nodes:
        matched = await _match_best_agent(node.description, node.agent_type, agents_by_type)
        # 从意图解析结果中提取语言和框架约束
        constraints = intent.parsed.get("constraints", {}) if intent.parsed else {}
        language = constraints.get("language", "python")
        framework = constraints.get("framework", "")
        sub = SubTask(
            task_id=task.id,
            node_id=node.node_id,
            agent_id=matched.id if matched else None,
            description=node.description,
            dependencies=node.dependencies,
            status="pending",
            input_data={
                "description": node.description,
                "agent_type": node.agent_type,
                "task": intent.user_input,
                "language": language,
                "framework": framework,
                "semantic_context": intent.semantic_context,
                # 文件级归属 + 项目清单：执行引擎据此注入项目上下文、判定"谁写哪个文件"
                "files": list(node.files or []),
                "project": dag.project,
            },
        )
        db.add(sub)

    await db.commit()
    await db.refresh(task)
    return task


def _prepend_plan_node(
    subtasks_def: list[dict],
    user_input: str,
    has_plan_agent: bool,
) -> list[dict]:
    """在 DAG 前插入规划节点，使规划产物被后续根节点消费。"""
    if not has_plan_agent or not subtasks_def:
        return subtasks_def

    existing_ids = {str(st.get("node_id")) for st in subtasks_def}
    plan_node_id = "plan_0"
    index = 1
    while plan_node_id in existing_ids:
        plan_node_id = f"plan_{index}"
        index += 1

    for st in subtasks_def:
        deps = st.get("dependencies") or []
        if not deps:
            st["dependencies"] = [plan_node_id]

    subtasks_def.insert(0, {
        "node_id": plan_node_id,
        "agent_type": "plan_agent",
        "description": f"为以下需求生成可执行计划：{user_input}",
        "dependencies": [],
    })
    return subtasks_def


async def _match_best_agent(
    description: str,
    agent_type: str,
    agents_by_type: dict[str, list],
) -> Agent | None:
    """使用 FAISS 语义搜索匹配最适合的 Agent。

    优先使用 search_agents 语义相似度排序，退化为类型匹配。
    """
    try:
        from app.core.agent_discovery import search_agents

        candidates = agents_by_type.get(agent_type, [])
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        # 语义搜索 — 按描述对同类型 Agent 排序（embedding 为同步阻塞调用）
        # 传入当前有效候选 id，让陈旧索引（多 worker 下其它进程注册/下线 Agent）自动弃用
        valid_ids = {c.id for c in candidates}
        scored = await asyncio.to_thread(
            search_agents, description, max(len(candidates), 5), valid_ids
        )
        scored_ids = {agent_id: score for agent_id, score in scored}

        best_score = max(
            (scored_ids[c.id] for c in candidates if c.id in scored_ids),
            default=-1.0,
        )
        if best_score > 0.3:
            # 语义分为主，叠加实时负载：避免把新子任务继续压给 busy 实例
            from app.core.agent_metrics import success_rates
            from app.core.agent_scheduler import rank_candidates

            rates = await success_rates([c.id for c in candidates])
            sorted_candidates = rank_candidates(candidates, scored_ids, success_rates=rates)
            best = sorted_candidates[0]
            logger.info(
                f"[AgentDiscovery] 语义+负载匹配: {best.name}({best.id[:8]}) "
                f"score={scored_ids.get(best.id, 0.0):.2f} status={best.status} "
                f"for '{description[:40]}'"
            )
            return best

        # 最高分 <= 0.3：语义排序不可信（索引陈旧或描述与能力不相关），
        # 不再静默采用语义顺序，退回确定性的类型匹配默认顺序
        logger.warning(
            f"[AgentDiscovery] 语义匹配分数过低 (best={best_score:.2f} <= 0.3)，"
            f"退回类型匹配默认顺序 (agent_type={agent_type}, "
            f"description='{description[:40]}')"
        )
        return candidates[0]
    except Exception:
        # FAISS 索引未构建或无 agent → 降级为类型匹配
        candidates = agents_by_type.get(agent_type, [])
        return candidates[0] if candidates else None


async def get_task(db: AsyncSession, task_id: str) -> TaskModel:
    result = await db.execute(
        select(TaskModel).where(TaskModel.id == task_id)
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task
