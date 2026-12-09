"""任务服务：由意图解析结果创建任务与子任务，固化执行档位、分工模式并完成合同网授标。"""

import asyncio
import copy

from fastapi import HTTPException
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.agent_scope import agent_owner_scope
from app.core.task_orchestrator import build_dag, validate_dag
from app.core.team_formation import (
    ORCHESTRATOR_ID,
    TEAM_MODE_IOA,
    form_team,
    normalize_agent_type,
    persist_team_messages,
    resolve_team_mode,
)
from app.models.agent import Agent
from app.models.intent import Intent
from app.models.task import SubTask
from app.models.task import Task as TaskModel


async def create_task_from_intent(
    db: AsyncSession,
    intent_id: str,
    owner_id: str | None = None,
    runtime_profile: str = "flash",
    team_mode: str | None = None,
) -> TaskModel:
    """由已解析的意图创建任务与子任务：固化执行档位与分工模式，校验 DAG 并完成合同网授标。"""
    from app.core.execution_router import engine_version_for, new_trace_id, normalize_profile

    profile = normalize_profile(runtime_profile)
    # 分工模式随任务固化：之后的执行、重投与续跑都只读这个值，改全局配置
    # 或重启实验后端都不会把已有任务从合同网主线切到 IoA 对照链路。
    mode = resolve_team_mode(
        team_mode,
        default=settings.team_mode,
        experiment_enabled=settings.team_experiment_enabled,
    )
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

    # 授标只能在任务归属者可见的 Agent 里选：本人 + 全局（owner_id IS NULL）。
    # 不过滤会在一人一 Agent 的多租户部署里把提示词发到别人的进程。
    task_owner_id = owner_id if owner_id is not None else intent.owner_id
    agents_result = await db.execute(
        select(Agent).where(
            Agent.status.in_(["online", "busy"]),
            agent_owner_scope(task_owner_id),
        )
    )
    all_agents = agents_result.scalars().all()

    # 若规划智能体在线，则在 DAG 最前面插入规划节点，
    # 所有原根节点依赖它，规划结果会通过依赖上下文传给后续 Agent。
    subtasks_def = _prepend_plan_node(
        copy.deepcopy(subtasks_def),
        intent.user_input,
        any(normalize_agent_type(a.type) == "plan" for a in all_agents),
    )

    dag = build_dag(subtasks_def, project=intent.parsed.get("project_spec") or {})

    # DAG 结构校验：检查依赖完整性 + 无环
    if not validate_dag(dag):
        raise HTTPException(status_code=400, detail="意图生成的 DAG 依赖不合法（存在环或悬空依赖）")

    # 集中式能力市场：逐节点发起 CfP，按类型/能力匹配 + 语义 + 负载 + 成功率授标。
    # 组队结果同时写入 dag["team"] 与 messages 表（可审计），不是内存里的假流程。
    awards = await _form_team_awards(dag.nodes, all_agents)
    awards_by_node = {award.node_id: award for award in awards}
    for node in dag.nodes:
        node.agent_id = awards_by_node[node.node_id].selected_agent_id

    dag_dict = dag.model_dump()
    im_group = mode == TEAM_MODE_IOA
    dag_dict["team"] = {
        # mode 是执行期唯一依据；protocol/market 保留给前端与审计读取。
        "mode": mode,
        # ioa-im-group-v1：执行时按层建群协商，这里的 awards 只是创建时的临时绑定
        # （协商失败时的回退依据）；centralized-cfp-v1：创建时一次性授标即最终绑定。
        "protocol": "ioa-im-group-v1" if im_group else "centralized-cfp-v1",
        "provisional": im_group,
        "market": "im_group" if im_group else "capability",
        "orchestrator": ORCHESTRATOR_ID,
        "awards": [award.summary() for award in awards],
    }

    task = TaskModel(
        intent_id=intent_id,
        owner_id=task_owner_id,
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

    # 组队信封（CfP/PROPOSE/ACCEPT/REJECT）与任务同事务落库，失败整单回滚。
    # im_group 模式不合成这些信封：Agent 的真实表态发生在执行时的群聊里，
    # 事后替它"补一份投标"会把集中式打分冒充成协商记录。
    if not im_group:
        persist_team_messages(db, task.id, awards)

    # 项目级规划优先：project_spec 已经合并了 constraints 与子任务文件，
    # 语言/框架以它为准，避免 constraints 与 project_spec 各说一套。
    project = intent.parsed.get("project_spec") or {}
    constraints = intent.parsed.get("constraints", {}) if intent.parsed else {}
    language = project.get("language") or constraints.get("language", "python")
    framework = project.get("framework") or constraints.get("framework", "")

    for node in dag.nodes:
        award = awards_by_node[node.node_id]
        selected_bid = award.selected_bid()
        sub = SubTask(
            task_id=task.id,
            node_id=node.node_id,
            agent_id=award.selected_agent_id,
            description=node.description,
            dependencies=node.dependencies,
            priority=node.priority,
            acceptance=list(node.acceptance or []),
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
                "priority": node.priority,
                "acceptance": list(node.acceptance or []),
                "project": dag.project,
                # 组队依据：跨类型授标时，执行侧可解释"为什么是这个 Agent"
                "team_bid": selected_bid.to_dict() if selected_bid else None,
                "team_mode": mode,
            },
        )
        db.add(sub)

    await db.commit()
    await db.refresh(task)
    return task


async def _form_team_awards(nodes: list, agents: list):
    """收集语义分与成功率，交给纯函数能力市场授标。"""
    if not agents:
        return form_team(nodes, [])

    semantic_scores: dict[str, dict[str, float]] = {}
    try:
        from app.core.agent_discovery import search_agents

        valid_ids = {agent.id for agent in agents}
        for node in nodes:
            # 全量候选一次检索：跨类型 Agent 也可能凭能力中标，不能只看同类型
            pairs = await asyncio.to_thread(
                search_agents,
                node.description,
                max(len(agents), 5),
                valid_ids,
            )
            semantic_scores[node.node_id] = {
                agent_id: float(score) for agent_id, score in pairs
            }
    except Exception as exc:  # noqa: BLE001 - 索引未建/依赖缺失时退化为默认语义分
        logger.warning(f"[Team] 语义检索不可用，使用默认语义分: {exc}")
        semantic_scores = {}

    try:
        from app.core.agent_metrics import success_rates

        rates = await success_rates([agent.id for agent in agents])
    except Exception:  # noqa: BLE001 - Redis 不可用时不参与成功率加权
        rates = {}

    return form_team(nodes, agents, semantic_scores, success_rates=rates)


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


async def get_task(db: AsyncSession, task_id: str) -> TaskModel:
    """按 ID 读取任务。"""
    result = await db.execute(
        select(TaskModel).where(TaskModel.id == task_id)
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task
