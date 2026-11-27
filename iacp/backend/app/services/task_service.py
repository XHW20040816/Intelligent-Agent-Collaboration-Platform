import asyncio
import copy
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from loguru import logger
from app.models.task import Task as TaskModel, SubTask
from app.models.intent import Intent
from app.models.agent import Agent
from app.core.task_orchestrator import build_dag, validate_dag


async def create_task_from_intent(
    db: AsyncSession,
    intent_id: str,
    owner_id: str | None = None,
) -> TaskModel:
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

    dag = build_dag(subtasks_def)

    # DAG 结构校验：检查依赖完整性 + 无环
    if not validate_dag(dag):
        raise HTTPException(status_code=400, detail="意图生成的 DAG 依赖不合法（存在环或悬空依赖）")

    dag_dict = dag.model_dump()

    task = TaskModel(
        intent_id=intent_id,
        owner_id=owner_id if owner_id is not None else intent.owner_id,
        dag_definition=dag_dict,
        status="pending",
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)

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
        scored = await asyncio.to_thread(
            search_agents, description, max(len(candidates), 5)
        )
        scored_ids = {agent_id: score for agent_id, score in scored}

        # 按得分降序，未搜到的排末尾
        sorted_candidates = sorted(
            candidates,
            key=lambda a: scored_ids.get(a.id, -1.0),
            reverse=True,
        )
        best = sorted_candidates[0]
        if scored_ids.get(best.id, -1) > 0.3:
            logger.info(
                f"[AgentDiscovery] 语义匹配: {best.name}({best.id[:8]}) "
                f"score={scored_ids[best.id]:.2f} for '{description[:40]}'"
            )
        return best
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
