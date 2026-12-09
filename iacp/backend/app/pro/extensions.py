"""Pro 三项扩展：Neo4j 只读图投影、AutoGen 规划审查、CrewAI 文档流水线。

约束（对应实施方案 7.7 / 7.8 / 7.9）：
- 依赖未安装或未启用时一律"隔离并跳过"，主链路不受影响；
- 不直接修改 Task/SubTask/Checkpoint，只返回结构化结果；
- 所有外部写入使用稳定业务 ID 幂等 MERGE，可从事件全量重建；
- 诚实标签：``backend`` 字段只反映实际执行的后端——只有 autogen/crewai
  真正驱动了讨论/流水线时才标注 "autogen-agentchat"/"crewai"，其余一律
  标注内置实现，绝不因为装了包就谎报。
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable

from loguru import logger

from app.config import settings
from app.core.observability import log_swallowed

# 维度中文名（审查提示词与判定器共用，避免两处各写一份导致口径漂移）
DIMENSION_LABELS = {
    "data_consistency": "数据一致性（唯一性/并发/事务边界）",
    "idempotency": "幂等性（重复投递/重试安全）",
    "failure_handling": "失败处理（降级/兜底/超时）",
    "observability": "可观测性（监控指标/日志/告警）",
}

# 规划质量评分标准：编排内部审查与统一审查者共用同一口径。
# 关键点是"具体机制才算覆盖、笼统承诺不算"——否则审查者会奖励短而含糊的
# 方案、惩罚长而具体的方案（细节越多被挑出的缺口越多），把质量差异测反。
PLAN_QUALITY_RUBRIC = (
    "质量标准（四个质量维度，必须有可执行的具体机制才算覆盖，笼统承诺不算）：\n"
    "1) 数据一致性：给出唯一性/并发控制/事务边界的具体机制"
    "（如独立发号器、原子扣减、条件写、锁粒度）。\n"
    "2) 幂等性：给出幂等键、去重表或唯一约束等具体设计，"
    "说明重复投递/重试时如何不重复生效。\n"
    "3) 失败处理：给出超时、重试、降级/兜底、回滚与补偿的具体策略。\n"
    "4) 可观测性：给出具体监控指标、日志字段与告警阈值。\n"
    "判定规则：四个维度都有具体机制、且没有阻断性的需求遗漏 → accepted=true；"
    "任一维度只有笼统表述（如只写“保证幂等”“做好监控”）→ accepted=false。\n"
    "判定只看机制是否具体，不因方案篇幅长或细节多而扣分。"
)

# ─── Neo4j ────────────────────────────────────────────────────────────

_neo4j_driver = None


def neo4j_available() -> bool:
    try:
        import neo4j  # noqa: F401
    except Exception:
        return False
    return True


def _get_driver():
    global _neo4j_driver
    if _neo4j_driver is None:
        from neo4j import AsyncGraphDatabase

        _neo4j_driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_password or ""),
        )
    return _neo4j_driver


async def close_neo4j() -> None:
    global _neo4j_driver
    if _neo4j_driver is not None:
        try:
            await _neo4j_driver.close()
        except Exception as exc:
            log_swallowed(__name__, "close_neo4j", exc, level="warning")
        _neo4j_driver = None


async def sync_ontology_event(payload: dict) -> dict:
    """把一条 Ontology/知识变更幂等写入图投影。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"status": "skipped", "reason": "neo4j disabled or driver missing"}
    concept_id = payload.get("concept_id") or payload.get("id")
    if not concept_id:
        return {"status": "skipped", "reason": "missing concept_id"}

    driver = _get_driver()

    async def _write(tx) -> None:
        # owner_id 参与 MERGE 键：不同用户可能产生同名概念（如 agent:code_agent），
        # 只按 concept_id 合并会把多个用户的证据挂到同一节点，造成跨用户可见。
        await tx.run(
            "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
            "SET c.name = $name, c.updated_at = $updated_at",
            concept_id=str(concept_id),
            name=payload.get("name") or "",
            owner_id=payload.get("owner_id"),
            updated_at=payload.get("occurred_at"),
        )
        if payload.get("article_id"):
            await tx.run(
                "MERGE (a:KnowledgeArticle {article_id: $article_id, owner_id: $owner_id}) "
                "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
                "MERGE (c)-[:DESCRIBED_BY]->(a)",
                article_id=str(payload["article_id"]),
                concept_id=str(concept_id),
                owner_id=payload.get("owner_id"),
            )
        if payload.get("evidence_id"):
            await tx.run(
                "MERGE (e:Evidence {evidence_id: $evidence_id, owner_id: $owner_id}) "
                "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
                "MERGE (c)-[:SUPPORTED_BY]->(e)",
                evidence_id=str(payload["evidence_id"]),
                concept_id=str(concept_id),
                owner_id=payload.get("owner_id"),
            )
        if payload.get("project_id"):
            await tx.run(
                "MERGE (p:Project {project_id: $project_id, owner_id: $owner_id}) "
                "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
                "MERGE (c)-[:MENTIONED_IN]->(p)",
                project_id=str(payload["project_id"]),
                concept_id=str(concept_id),
                owner_id=payload.get("owner_id"),
            )

    try:
        async with driver.session() as session:
            await session.execute_write(_write)
        return {"status": "ok", "concept_id": str(concept_id)}
    except Exception as exc:  # noqa: BLE001 - 图服务故障不阻断主任务
        logger.warning(f"[Neo4j] 同步失败（已隔离）: {exc}")
        return {"status": "error", "error": str(exc)[:300]}


async def trace_concept(
    concept_id: str,
    depth: int = 3,
    owner_id: str | None = None,
    allow_all: bool = False,
) -> dict:
    """多跳追溯：概念 → 知识文章 → 证据 → 子任务 → 项目。

    allow_all=False 时必须命中 owner_id 相同的起始概念：图里挂了任务产物
    （可能含凭据），不能因为知道 concept_id 就跨用户遍历。
    """
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "concept_id": concept_id, "nodes": [], "relationships": []}
    depth = max(1, min(int(depth), 5))
    cypher = (
        f"MATCH path = (c:Concept {{concept_id: $concept_id}})-[*1..{depth}]-(n) "
        "WHERE $allow_all OR c.owner_id = $owner_id "
        "RETURN path LIMIT 100"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher,
                concept_id=str(concept_id),
                owner_id=owner_id,
                allow_all=bool(allow_all),
            )
            records = [record["path"] async for record in result]
        nodes, rels = [], []
        for path in records:
            for node in path.nodes:
                nodes.append({"labels": list(node.labels), "properties": dict(node)})
            for rel in path.relationships:
                rels.append(
                    {"type": rel.type, "start": rel.start_node.get("concept_id") or rel.start_node.get("project_id") or rel.start_node.get("article_id") or rel.start_node.get("evidence_id") or rel.start_node.get("subtask_id"),
                     "end": rel.end_node.get("concept_id") or rel.end_node.get("project_id") or rel.end_node.get("article_id") or rel.end_node.get("evidence_id") or rel.end_node.get("subtask_id")}
                )
        return {"enabled": True, "concept_id": concept_id, "nodes": nodes, "relationships": rels}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 查询失败（返回空结果）: {exc}")
        return {"enabled": False, "concept_id": concept_id, "nodes": [], "relationships": [], "error": str(exc)[:300]}


async def related_concepts(
    concept_id_a: str,
    concept_id_b: str,
    depth: int = 4,
    owner_id: str | None = None,
    allow_all: bool = False,
) -> dict:
    """两个业务概念之间经知识与证据形成的关联路径（方案 7.7 查询 2）。

    只在两个端点概念都属于同一 owner 时才允许跨用户遍历。
    """
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "paths": []}
    depth = max(1, min(int(depth), 5))
    cypher = (
        "MATCH (a:Concept {concept_id: $a}), (b:Concept {concept_id: $b}) "
        f"MATCH path = shortestPath((a)-[*1..{depth}]-(b)) "
        "WHERE $allow_all OR (a.owner_id = $owner_id AND b.owner_id = $owner_id) "
        "RETURN path LIMIT 20"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher, a=str(concept_id_a), b=str(concept_id_b),
                owner_id=owner_id, allow_all=bool(allow_all),
            )
            paths = [record["path"] async for record in result]
        return {
            "enabled": True,
            "paths": [
                {
                    "nodes": [
                        {"labels": list(n.labels), "properties": dict(n)} for n in p.nodes
                    ],
                    "length": len(p.relationships),
                }
                for p in paths
            ],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 关联路径查询失败（返回空结果）: {exc}")
        return {"enabled": False, "paths": [], "error": str(exc)[:300]}


async def project_concepts(
    project_id: str,
    owner_id: str | None = None,
    allow_all: bool = False,
) -> dict:
    """项目产物涉及的概念及其知识来源（方案 7.7 查询 3）。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "concepts": []}
    cypher = (
        "MATCH (p:Project {project_id: $project_id})<-[:MENTIONED_IN]-(c:Concept) "
        "OPTIONAL MATCH (c)-[:DESCRIBED_BY]->(a:KnowledgeArticle) "
        "WHERE $allow_all OR c.owner_id = $owner_id "
        "RETURN c.concept_id AS concept_id, c.name AS name, "
        "collect(DISTINCT a.article_id) AS articles LIMIT 100"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher, project_id=str(project_id), owner_id=owner_id,
                allow_all=bool(allow_all),
            )
            rows = [dict(record) async for record in result]
        return {"enabled": True, "concepts": rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 项目概念查询失败（返回空结果）: {exc}")
        return {"enabled": False, "concepts": [], "error": str(exc)[:300]}


async def sync_task_event(payload: dict) -> dict:
    """把任务/子任务生命周期事件幂等投影成执行图。

    图里不只有"知识"，还有"谁在什么任务里、用哪个 Agent、碰了哪些文件"。
    这让 Kafka 的 task.status_changed 有了第二个消费者（通知之外），也让
    Neo4j 从纯知识投影升级为执行知识图：文件影响面、任务血缘都能查。
    """
    if not settings.neo4j_enabled or not neo4j_available():
        return {"status": "skipped", "reason": "neo4j disabled or driver missing"}
    task_id = payload.get("task_id")
    owner_id = payload.get("owner_id")
    if not task_id or not owner_id:
        return {"status": "skipped", "reason": "missing task_id/owner_id"}

    status = str(payload.get("status") or "unknown")
    subtask_id = payload.get("subtask_id")
    node_id = payload.get("node_id")
    agent_type = payload.get("agent_type")
    files = [str(f) for f in (payload.get("files") or []) if isinstance(f, str)]
    updated_at = payload.get("occurred_at")

    async def _write(tx) -> None:
        await tx.run(
            "MERGE (t:Task {task_id: $task_id, owner_id: $owner_id}) "
            "SET t.status = $status, t.runtime_profile = $runtime_profile, "
            "t.engine_version = $engine_version, t.updated_at = $updated_at",
            task_id=str(task_id),
            owner_id=str(owner_id),
            status=status,
            runtime_profile=payload.get("runtime_profile") or "",
            engine_version=payload.get("engine_version") or "",
            updated_at=updated_at,
        )
        if not subtask_id:
            return
        await tx.run(
            "MERGE (s:SubTask {subtask_id: $subtask_id, owner_id: $owner_id}) "
            "SET s.node_id = $node_id, s.status = $status, s.agent_type = $agent_type, "
            "s.updated_at = $updated_at "
            "MERGE (t:Task {task_id: $task_id, owner_id: $owner_id}) "
            "MERGE (t)-[:HAS_SUBTASK]->(s)",
            subtask_id=str(subtask_id),
            task_id=str(task_id),
            owner_id=str(owner_id),
            node_id=node_id or "",
            status=status,
            agent_type=agent_type or "",
            updated_at=updated_at,
        )
        if agent_type:
            await tx.run(
                "MERGE (a:Agent {agent_type: $agent_type, owner_id: $owner_id}) "
                "MERGE (s:SubTask {subtask_id: $subtask_id, owner_id: $owner_id}) "
                "MERGE (s)-[:EXECUTED_BY]->(a)",
                agent_type=str(agent_type),
                owner_id=str(owner_id),
                subtask_id=str(subtask_id),
            )
        if files:
            await tx.run(
                "UNWIND $files AS path "
                "MERGE (f:File {path: path, owner_id: $owner_id}) "
                "MERGE (s:SubTask {subtask_id: $subtask_id, owner_id: $owner_id}) "
                "MERGE (s)-[:TOUCHED]->(f)",
                files=files,
                owner_id=str(owner_id),
                subtask_id=str(subtask_id),
            )

    try:
        async with _get_driver().session() as session:
            await session.execute_write(_write)
        return {"status": "ok", "task_id": str(task_id)}
    except Exception as exc:  # noqa: BLE001 - 图服务故障不阻断主任务
        logger.warning(f"[Neo4j] 任务图投影失败（已隔离）: {exc}")
        return {"status": "error", "error": str(exc)[:300]}


async def task_graph(
    task_id: str,
    owner_id: str | None = None,
    allow_all: bool = False,
) -> dict:
    """任务执行血缘：Task → SubTask → Agent / File。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "task": None, "subtasks": [], "agents": [], "files": []}
    cypher = (
        "MATCH (t:Task {task_id: $task_id}) "
        "WHERE $allow_all OR t.owner_id = $owner_id "
        "OPTIONAL MATCH (t)-[:HAS_SUBTASK]->(s:SubTask) "
        "OPTIONAL MATCH (s)-[:EXECUTED_BY]->(a:Agent) "
        "OPTIONAL MATCH (s)-[:TOUCHED]->(f:File) "
        "RETURN t, collect(DISTINCT s) AS subtasks, "
        "collect(DISTINCT a) AS agents, collect(DISTINCT f) AS files LIMIT 1"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher, task_id=str(task_id), owner_id=owner_id,
                allow_all=bool(allow_all),
            )
            row = await result.single()
        if row is None:
            return {"enabled": True, "task": None, "subtasks": [], "agents": [], "files": []}
        return {
            "enabled": True,
            "task": dict(row["t"]),
            "subtasks": [dict(s) for s in row["subtasks"] if s is not None],
            "agents": [dict(a) for a in row["agents"] if a is not None],
            "files": [dict(f) for f in row["files"] if f is not None],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 任务血缘查询失败（返回空结果）: {exc}")
        return {
            "enabled": False, "task": None, "subtasks": [], "agents": [],
            "files": [], "error": str(exc)[:300],
        }


async def file_impact(
    file_path: str,
    owner_id: str | None = None,
    allow_all: bool = False,
) -> dict:
    """文件影响面：哪些任务/子任务改过这个文件，用于修复范围判断。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "tasks": []}
    cypher = (
        "MATCH (f:File {path: $path}) "
        "WHERE $allow_all OR f.owner_id = $owner_id "
        "MATCH (s:SubTask)-[:TOUCHED]->(f) "
        "MATCH (t:Task)-[:HAS_SUBTASK]->(s) "
        "RETURN DISTINCT t.task_id AS task_id, t.status AS task_status, "
        "s.subtask_id AS subtask_id, s.node_id AS node_id, "
        "s.agent_type AS agent_type LIMIT 100"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher, path=str(file_path), owner_id=owner_id,
                allow_all=bool(allow_all),
            )
            rows = [dict(record) async for record in result]
        return {"enabled": True, "tasks": rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 文件影响面查询失败（返回空结果）: {exc}")
        return {"enabled": False, "tasks": [], "error": str(exc)[:300]}


async def graph_context_for_concepts(
    concept_ids: list[str],
    owner_id: str | None = None,
    limit: int = 5,
) -> dict:
    """按 Ontology 概念取图上的文章/证据，作为意图解析的第四层上下文。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "concepts": []}
    ids = [str(cid) for cid in (concept_ids or []) if cid][:10]
    if not ids or not owner_id:
        return {"enabled": True, "concepts": []}
    cypher = (
        "MATCH (c:Concept) WHERE c.concept_id IN $concept_ids AND c.owner_id = $owner_id "
        "OPTIONAL MATCH (c)-[:DESCRIBED_BY]->(a:KnowledgeArticle) "
        "OPTIONAL MATCH (c)-[:SUPPORTED_BY]->(e:Evidence) "
        "RETURN c.concept_id AS concept_id, c.name AS name, "
        "collect(DISTINCT a.title) AS articles, count(DISTINCT e) AS evidence_count "
        "LIMIT $limit"
    )
    try:
        async with _get_driver().session() as session:
            result = await session.run(
                cypher, concept_ids=ids, owner_id=str(owner_id),
                limit=max(1, min(int(limit), 20)),
            )
            rows = [dict(record) async for record in result]
        return {"enabled": True, "concepts": rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 图上下文查询失败（返回空结果）: {exc}")
        return {"enabled": False, "concepts": [], "error": str(exc)[:300]}


async def rebuild_graph_projection(batch_size: int = 200) -> dict:
    """从 PostgreSQL Ontology 主数据全量重建图投影（方案 11.5）。

    重建 Concept / KnowledgeArticle / Evidence 节点与知识边（幂等 MERGE），
    并从业务表重建 Task / SubTask / Agent / File 执行图；不再依赖 Kafka
    保留期内的历史事件。"""
    if not settings.neo4j_enabled or not neo4j_available():
        return {"enabled": False, "reason": "neo4j disabled or driver missing"}

    from sqlalchemy import select

    from app.db import async_session
    from app.models.knowledge import KnowledgeArticle
    from app.models.ontology import OntologyConcept
    from app.models.task import SubTask
    from app.models.task import Task as TaskModel

    async with async_session() as db:
        concepts = (
            (await db.execute(select(OntologyConcept))).scalars().all()
        )
        articles = (
            (await db.execute(select(KnowledgeArticle))).scalars().all()
        )
        tasks = (await db.execute(select(TaskModel))).scalars().all()
        subtasks = (await db.execute(select(SubTask))).scalars().all()

    concept_by_id = {c.id: c for c in concepts}
    # 图里的所有节点都以 (业务 id, owner_id) 为复合键。重建时不能只按 id
    # MERGE：concept_id 相同但属于不同用户的文章会被挂到同一节点，之后
    # trace_concept 按 owner 过滤反而查不到，或者跨 owner 看到别人的标题。
    concept_rows: dict[tuple[str, str], dict] = {}
    article_rows: dict[tuple[str, str], dict] = {}
    evidence_rows: dict[tuple[str, str], dict] = {}
    described_by: list[dict] = []
    supported_by: list[dict] = []
    for a in articles:
        owner_id = a.owner_id or ""
        article_rows[(a.id, owner_id)] = {
            "article_id": a.id,
            "title": a.title,
            "owner_id": owner_id,
        }
        for cid in a.concept_ids or []:
            concept = concept_by_id.get(cid)
            if concept is None:
                # 概念主数据已删除：不要在图里凭空造一个空概念节点
                continue
            concept_rows[(cid, owner_id)] = {
                "concept_id": cid,
                "name": concept.name,
                "domain": concept.domain or "",
                "definition": concept.definition or "",
                "owner_id": owner_id,
            }
            described_by.append(
                {"concept_id": cid, "article_id": a.id, "owner_id": owner_id}
            )
        for eid in a.evidence_ids or []:
            evidence_rows[(eid, owner_id)] = {
                "evidence_id": eid,
                "owner_id": owner_id,
            }
            for cid in a.concept_ids or []:
                if cid in concept_by_id:
                    supported_by.append(
                        {"concept_id": cid, "evidence_id": eid, "owner_id": owner_id}
                    )

    # 执行图也一起重建：任务/子任务/Agent/文件都能从 PostgreSQL 主数据恢复，
    # 不必依赖 Kafka 保留期内的历史事件。
    task_owner = {t.id: (t.owner_id or "") for t in tasks}
    task_rows = [
        {
            "task_id": t.id,
            "owner_id": t.owner_id or "",
            "status": t.status or "",
            "runtime_profile": t.runtime_profile or "",
            "engine_version": t.engine_version or "",
        }
        for t in tasks
    ]
    subtask_rows: list[dict] = []
    agent_rows: dict[tuple[str, str], dict] = {}
    file_rows: dict[tuple[str, str], dict] = {}
    has_subtask: list[dict] = []
    executed_by: list[dict] = []
    touched: list[dict] = []
    for st in subtasks:
        owner_id = task_owner.get(st.task_id)
        if not owner_id:
            continue
        agent_type = str((st.input_data or {}).get("agent_type") or "")
        subtask_rows.append(
            {
                "subtask_id": st.id,
                "task_id": st.task_id,
                "owner_id": owner_id,
                "node_id": st.node_id or "",
                "status": st.status or "",
                "agent_type": agent_type,
            }
        )
        has_subtask.append(
            {"task_id": st.task_id, "subtask_id": st.id, "owner_id": owner_id}
        )
        if agent_type:
            agent_rows[(agent_type, owner_id)] = {
                "agent_type": agent_type,
                "owner_id": owner_id,
            }
            executed_by.append(
                {
                    "subtask_id": st.id,
                    "agent_type": agent_type,
                    "owner_id": owner_id,
                }
            )
        for path in (st.input_data or {}).get("files") or []:
            if not isinstance(path, str):
                continue
            file_rows[(path, owner_id)] = {"path": path, "owner_id": owner_id}
            touched.append(
                {"subtask_id": st.id, "path": path, "owner_id": owner_id}
            )

    try:
        async with _get_driver().session() as session:
            for rows, stmt in (
                (list(concept_rows.values()), "UNWIND $rows AS r MERGE (c:Concept {concept_id: r.concept_id, owner_id: r.owner_id}) SET c.name = r.name, c.domain = r.domain, c.definition = r.definition"),
                (list(article_rows.values()), "UNWIND $rows AS r MERGE (a:KnowledgeArticle {article_id: r.article_id, owner_id: r.owner_id}) SET a.title = r.title"),
                (list(evidence_rows.values()), "UNWIND $rows AS r MERGE (e:Evidence {evidence_id: r.evidence_id, owner_id: r.owner_id})"),
            ):
                for i in range(0, len(rows), batch_size):
                    await session.run(stmt, rows=rows[i : i + batch_size])
            for rows, stmt in (
                (described_by, "UNWIND $rows AS r MERGE (c:Concept {concept_id: r.concept_id, owner_id: r.owner_id}) MERGE (a:KnowledgeArticle {article_id: r.article_id, owner_id: r.owner_id}) MERGE (c)-[:DESCRIBED_BY]->(a)"),
                (supported_by, "UNWIND $rows AS r MERGE (c:Concept {concept_id: r.concept_id, owner_id: r.owner_id}) MERGE (e:Evidence {evidence_id: r.evidence_id, owner_id: r.owner_id}) MERGE (c)-[:SUPPORTED_BY]->(e)"),
            ):
                for i in range(0, len(rows), batch_size):
                    await session.run(stmt, rows=rows[i : i + batch_size])
            for rows, stmt in (
                (task_rows, "UNWIND $rows AS r MERGE (t:Task {task_id: r.task_id, owner_id: r.owner_id}) SET t.status = r.status, t.runtime_profile = r.runtime_profile, t.engine_version = r.engine_version"),
                (subtask_rows, "UNWIND $rows AS r MERGE (s:SubTask {subtask_id: r.subtask_id, owner_id: r.owner_id}) SET s.node_id = r.node_id, s.status = r.status, s.agent_type = r.agent_type"),
                (list(agent_rows.values()), "UNWIND $rows AS r MERGE (a:Agent {agent_type: r.agent_type, owner_id: r.owner_id})"),
                (list(file_rows.values()), "UNWIND $rows AS r MERGE (f:File {path: r.path, owner_id: r.owner_id})"),
            ):
                for i in range(0, len(rows), batch_size):
                    await session.run(stmt, rows=rows[i : i + batch_size])
            for rows, stmt in (
                (has_subtask, "UNWIND $rows AS r MERGE (t:Task {task_id: r.task_id, owner_id: r.owner_id}) MERGE (s:SubTask {subtask_id: r.subtask_id, owner_id: r.owner_id}) MERGE (t)-[:HAS_SUBTASK]->(s)"),
                (executed_by, "UNWIND $rows AS r MERGE (s:SubTask {subtask_id: r.subtask_id, owner_id: r.owner_id}) MERGE (a:Agent {agent_type: r.agent_type, owner_id: r.owner_id}) MERGE (s)-[:EXECUTED_BY]->(a)"),
                (touched, "UNWIND $rows AS r MERGE (s:SubTask {subtask_id: r.subtask_id, owner_id: r.owner_id}) MERGE (f:File {path: r.path, owner_id: r.owner_id}) MERGE (s)-[:TOUCHED]->(f)"),
            ):
                for i in range(0, len(rows), batch_size):
                    await session.run(stmt, rows=rows[i : i + batch_size])
        return {
            "enabled": True,
            "concepts": len(concept_rows),
            "articles": len(article_rows),
            "evidence": len(evidence_rows),
            "described_by": len(described_by),
            "supported_by": len(supported_by),
            "tasks": len(task_rows),
            "subtasks": len(subtask_rows),
            "agents": len(agent_rows),
            "files": len(file_rows),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Neo4j] 全量重建失败: {exc}")
        return {"enabled": False, "error": str(exc)[:300]}


# ─── AutoGen（7.8：Pro LangGraph 规划与审查节点内部的动态讨论） ────────

_AUTOGEN_PLANNER = "iacp_planner"
_AUTOGEN_REVIEWER = "iacp_reviewer"


def autogen_available() -> bool:
    try:
        import autogen_agentchat  # noqa: F401
    except Exception:
        return False
    return True


def _autogen_model_client(model_config):
    """把 IACP 的模型配置转成 AutoGen 模型客户端。

    支持两种 API 格式：
    - ``openai_chat``：OpenAIChatCompletionClient；
    - ``anthropic_messages``：AnthropicChatCompletionClient（AutoGen 0.4.9+）。

    非官方模型名（如 deepseek/glm/qwen/claude）必须显式提供 ``model_info``，
    否则 0.4.x 会直接报 "model_info is required"。
    """
    model_info = {
        "vision": False,
        "function_calling": True,
        "json_output": True,
        "family": "unknown",
    }
    fmt = getattr(model_config, "api_format", "openai_chat")
    fmt = str(getattr(fmt, "value", fmt) or "openai_chat")

    kwargs: dict[str, Any] = {
        "model": model_config.model,
        "api_key": model_config.api_key,
        "model_info": model_info,
    }
    if model_config.base_url:
        kwargs["base_url"] = model_config.base_url

    if fmt == "anthropic_messages":
        from autogen_ext.models.anthropic import AnthropicChatCompletionClient

        # Anthropic SDK 固定拼 /v1/messages；base_url 自带 /v1 会变成 /v1/v1/messages。
        # 与 llm_client 的兼容处理保持一致，这里去掉尾部 /v1。
        base = str(kwargs.get("base_url") or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        if base:
            kwargs["base_url"] = base
        else:
            kwargs.pop("base_url", None)
        return AnthropicChatCompletionClient(**kwargs)

    from autogen_ext.models.openai import OpenAIChatCompletionClient

    return OpenAIChatCompletionClient(**kwargs)


_NEG_VERDICT_EN = (
    "NOT APPROVED",
    "NOT_APPROVED",
    "NOTAPPROVED",
    # 真实审查者用过 "CHANGES REQUESTED（不能输出 APPROVED）"：
    # 只匹配 APPROVED 会把它算成通过，必须先命中这里的否定式。
    "CHANGES REQUESTED",
    "CHANGE REQUESTED",
    "CHANGES_REQUESTED",
    "REQUEST CHANGES",
    "NEEDS REVISION",
    "NOT READY",
    "CANNOT APPROVE",
    "CANNOT OUTPUT APPROVED",
    "DO NOT APPROVE",
    "REJECT",
    "REVISE",
)
_NEG_VERDICT_ZH = (
    "不予通过",
    "不通过",
    "未通过",
    "不批准",
    "不可批准",
    "不建议通过",
    "拒绝",
    "驳回",
    "暂不通过",
    "暂不 APPROVED",
    "暂不APPROVED",
    "不能输出 APPROVED",
    "不能输出APPROVED",
    "不能通过",
    "需修订",
    "需补充",
    "待修订",
    "待补充",
)


def _is_negative_verdict(segment: str) -> bool:
    upper = segment.upper()
    return any(k in upper for k in _NEG_VERDICT_EN) or any(
        k in segment for k in _NEG_VERDICT_ZH
    )


def _is_positive_verdict(segment: str) -> bool:
    return "APPROVED" in segment.upper() or "通过" in segment or "批准" in segment


def _review_accepted(review_text: str) -> bool:
    """审查结论判定：先看"结论/判定"行，再退到最后一行，最后才全文兜底。

    两次踩坑：
    1. 先判 "APPROVED" 再判否定词，导致 "NOT APPROVED" 被算通过；
    2. 否定词全文扫描，正文里的 "暂不包含/暂不做项" 会把
       "## 结论：APPROVED" 误判为拒绝。
    结论必须由结论句决定，正文只作为没有结论句时的兜底。
    """
    text = str(review_text or "")
    cleaned = (
        text.replace("无需修订", "")
        .replace("无需补充", "")
        .replace("暂不做", "")
        .replace("暂不包含", "")
    )
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    verdict_lines: list[str] = []
    for line in lines:
        upper = line.upper()
        if "结论" in line or "判定" in line or "CONCLUSION" in upper:
            verdict_lines.append(line)
            break
    if not verdict_lines and lines:
        verdict_lines.append(lines[-1])
    for segment in verdict_lines:
        if _is_negative_verdict(segment):
            return False
        if _is_positive_verdict(segment):
            return True
    if _is_negative_verdict(cleaned):
        return False
    return _is_positive_verdict(cleaned)


def _usage_from_autogen_messages(messages: list) -> dict:
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    for msg in messages:
        mu = getattr(msg, "models_usage", None)
        if mu is None:
            continue
        usage["prompt_tokens"] += int(getattr(mu, "prompt_tokens", 0) or 0)
        usage["completion_tokens"] += int(getattr(mu, "completion_tokens", 0) or 0)
    return usage


def _transcript_from_autogen_messages(messages: list) -> list[dict]:
    out = []
    for msg in messages:
        content = getattr(msg, "content", "")
        out.append(
            {
                "source": str(getattr(msg, "source", "")),
                "content": content if isinstance(content, str) else str(content),
            }
        )
    return out


def _review_verdict(content: str, required_dimensions: list[str] | None = None) -> bool:
    """审查者发言的通过判定：优先解析 JSON 维度表，退回文本判定。

    必须维度里任何一项被标 false 都算不通过，避免"口头 APPROVED、维度表缺项"
    的自相矛盾输出混过去。
    """
    data = _extract_json_block(content or "") or {}
    if "accepted" in data:
        dims = data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {}
        required = list(required_dimensions or [])
        if any(dims.get(d) is False for d in required):
            return False
        return bool(data.get("accepted"))
    return _review_accepted(content or "")


def _autogen_termination(rounds_limit: int, required_dimensions: list[str] | None = None):
    """群聊终止条件：审查者给出**肯定式**通过才结束。

    不能直接用 TextMentionTermination("APPROVED")：它只做子串匹配，
    审查者说 "NOT APPROVED / 暂不 APPROVED / REVISE" 时也会命中，
    群聊在第一轮就终止，并且与 _review_accepted 一起把否定结论算成通过。
    这里复用同一套判定逻辑，保证"终止"和"验收"口径一致。

    不限来源时，规划者正文里只要出现 APPROVED（模板化输出、模型复述要求都
    可能带上），群聊会在第一个发言后就结束：rounds=0、缺审查意见。
    """
    from autogen_agentchat.base import TerminationCondition
    from autogen_agentchat.conditions import MaxMessageTermination
    from autogen_agentchat.messages import StopMessage

    required = list(required_dimensions or [])

    class _ReviewerApprovedTermination(TerminationCondition):
        def __init__(self) -> None:
            self._terminated = False

        @property
        def terminated(self) -> bool:
            return self._terminated

        async def __call__(self, messages) -> StopMessage | None:
            for message in messages:
                if getattr(message, "source", "") != _AUTOGEN_REVIEWER:
                    continue
                content = getattr(message, "content", "")
                if isinstance(content, str) and _review_verdict(content, required):
                    self._terminated = True
                    return StopMessage(
                        content="审查者确认通过",
                        source="_ReviewerApprovedTermination",
                    )
            return None

        async def reset(self) -> None:
            self._terminated = False

    return _ReviewerApprovedTermination() | MaxMessageTermination(
        max_messages=2 * rounds_limit + 2
    )


async def _plan_with_autogen(
    topic: str,
    context: str,
    model_config,
    rounds_limit: int,
    budget_chars: int,
    client_factory: Callable[..., object] | None = None,
    required_dimensions: list[str] | None = None,
) -> dict:
    """真实 AutoGen AgentChat：规划者/审查者 RoundRobin 群聊讨论。

    终止条件：审查者给出肯定式通过（复用 ``_review_verdict``）或达到最大
    轮次上限（MaxMessageTermination，规划者+审查者各一条记一轮）。
    ``client_factory`` 只为测试注入可回放的模型客户端，生产路径不传。
    规划者/审查者共用 ``PLAN_QUALITY_RUBRIC``，与统一审查者口径一致。
    """
    from autogen_agentchat.agents import AssistantAgent
    from autogen_agentchat.teams import RoundRobinGroupChat

    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(DIMENSION_LABELS.get(d, d) for d in required)
    client = (client_factory or _autogen_model_client)(model_config)
    planner = AssistantAgent(
        _AUTOGEN_PLANNER,
        model_client=client,
        system_message=(
            "你是任务规划者。只输出结论，不执行工具，不修改任何系统状态。\n"
            f"本题必须覆盖：{required_labels}。\n"
            f"{PLAN_QUALITY_RUBRIC}"
        ),
    )
    reviewer = AssistantAgent(
        _AUTOGEN_REVIEWER,
        model_client=client,
        system_message=(
            "你是审查者。按质量维度审查方案，指出缺口并给出结论。\n"
            f"本题必须覆盖：{required_labels}。\n"
            f"{PLAN_QUALITY_RUBRIC}\n"
            '只输出 JSON：{"accepted": true/false, "dimensions": '
            '{"data_consistency": true/false, "idempotency": true/false, '
            '"failure_handling": true/false, "observability": true/false}, '
            '"diagnosis": "缺口描述", "repair_suggestions": ["修复建议"]}'
        ),
    )
    termination = _autogen_termination(rounds_limit, required)
    team = RoundRobinGroupChat([planner, reviewer], termination_condition=termination)
    try:
        result = await team.run(
            task=f"需求：{topic}\n背景：{context}\n请给出分阶段可执行方案。"
        )
    finally:
        try:
            await client.close()
        except Exception as exc:
            log_swallowed(__name__, "_plan_with_autogen", exc, level="warning")

    messages = list(getattr(result, "messages", []) or [])
    plan_text = ""
    reviewer_texts: list[str] = []
    for msg in messages:
        content = getattr(msg, "content", "")
        if not isinstance(content, str):
            continue
        src = getattr(msg, "source", "")
        if src == _AUTOGEN_PLANNER:
            plan_text = content or plan_text
        elif src == _AUTOGEN_REVIEWER:
            reviewer_texts.append(content)
    review_text = reviewer_texts[-1] if reviewer_texts else ""
    return {
        "plan": plan_text,
        "rounds": len(reviewer_texts),
        "accepted": _review_verdict(review_text, required),
        "backend": "autogen-agentchat",
        "model_calls": len(
            [m for m in messages if getattr(m, "source", "") in (_AUTOGEN_PLANNER, _AUTOGEN_REVIEWER)]
        ),
        "usage": _usage_from_autogen_messages(messages),
        "review_notes": review_text[:2000],
        # 原始模型输出完整保存（7.8 验收要求）
        "transcript": _transcript_from_autogen_messages(messages),
    }


async def plan_with_review(
    topic: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    max_rounds: int | None = None,
    budget_chars: int = 12000,
    model_config=None,
    required_dimensions: list[str] | None = None,
) -> dict:
    """规划者/审查者有限轮讨论；只返回结构化方案，不写业务状态。

    后端选择：``pro_autogen_enabled`` 且依赖可用且提供模型配置时走真实
    AutoGen AgentChat 群聊；否则走内置确定性「规划—审查—修订」流程。
    真实后端异常时降级回内置流程，并在 ``degraded`` 中记录原因。

    ``required_dimensions`` 是本题必须覆盖的质量维度（来自评测集）；为空时
    只要求失败处理有具体机制，避免简单题被"四维齐全"的硬标准误杀。
    """
    rounds_limit = max(1, min(max_rounds or settings.pro_autogen_max_rounds, 5))
    context = (context or "")[:budget_chars]
    required = list(required_dimensions or ["failure_handling", "observability"])
    required_labels = "、".join(DIMENSION_LABELS.get(d, d) for d in required)

    degraded = ""
    if settings.pro_autogen_enabled and autogen_available() and model_config is not None:
        try:
            result = await _plan_with_autogen(
                topic,
                context,
                model_config,
                rounds_limit,
                budget_chars,
                required_dimensions=required_dimensions,
            )
        except Exception as exc:  # noqa: BLE001 - AutoGen 故障不阻断主链路
            logger.warning(f"[AutoGen] 群聊讨论失败，降级内置规划审查: {exc}")
            degraded = f"autogen degraded: {type(exc).__name__}: {exc}"[:300]
        else:
            result.update(
                {
                    "autogen_available": True,
                    "autogen_enabled": True,
                    "max_rounds": rounds_limit,
                    "degraded": "",
                }
            )
            return result

    async def ask(role: str, body: str) -> str:
        messages = [
            {"role": "system", "content": f"你是{role}。只输出结论，不执行工具，不修改任何系统状态。"},
            {"role": "user", "content": body[:budget_chars]},
        ]
        out = call_model(messages)
        if asyncio.iscoroutine(out):
            out = await out
        return str(out or "")

    plan = await ask(
        "任务规划者",
        f"需求：{topic}\n背景：{context}\n"
        f"请给出分阶段可执行方案，并重点对以下维度给出可执行的具体机制：{required_labels}。\n"
        f"{PLAN_QUALITY_RUBRIC}",
    )
    rounds = 0
    accepted = False
    model_calls = 1
    for _ in range(rounds_limit):
        review = await ask(
            "审查者",
            f"需求：{topic}\n方案：{plan}\n"
            f"请严格按四个质量维度逐项审查，本题必须覆盖：{required_labels}；"
            "这些维度缺失或含糊都必须拒绝。\n"
            f"{PLAN_QUALITY_RUBRIC}\n"
            '只输出 JSON：{"accepted": true/false, "dimensions": '
            '{"data_consistency": true/false, "idempotency": true/false, '
            '"failure_handling": true/false, "observability": true/false}, '
            '"diagnosis": "缺口描述", "repair_suggestions": ["修复建议"]}',
        )
        rounds += 1
        model_calls += 1
        data = _extract_json_block(review) or {}
        if "accepted" in data:
            dims = data.get("dimensions") if isinstance(data.get("dimensions"), dict) else {}
            # 必须维度里明确标了 false 就视为未通过，避免审查者口头 accepted=true
            # 但维度表仍缺项的自相矛盾输出；非必须维度不再强求
            if bool(data.get("accepted")) and not any(dims.get(d) is False for d in required):
                accepted = True
                break
            # 结构化意见精准回灌：诊断 + 修复建议，规划者只补缺口不整段重写
            feedback = str(data.get("diagnosis") or "").strip()
            missing = [DIMENSION_LABELS.get(d, d) for d in required if dims.get(d) is False]
            if missing:
                feedback = "未覆盖维度：" + "、".join(missing) + "\n" + feedback
            suggestions = [str(s) for s in (data.get("repair_suggestions") or [])][:10]
            if suggestions:
                feedback += "\n修复建议：\n" + "\n".join(f"- {s}" for s in suggestions)
            plan = await ask(
                "任务规划者",
                f"原方案：{plan}\n审查意见：{feedback}\n"
                "请只针对上述缺口修补，保留原方案有效部分，输出修订后的完整方案。",
            )
            model_calls += 1
            continue
        # 模型未按 JSON 输出时回退到文本判定
        if _review_accepted(review):
            accepted = True
            break
        plan = await ask(
            "任务规划者",
            f"原方案：{plan}\n审查意见：{review}\n请提交修订后的完整方案。",
        )
        model_calls += 1
    # 当前执行的是内置的「规划—审查—修订」确定性流程；autogen 仅作为
    # 可选依赖能力探测结果暴露，不能因为装了包就谎报实际使用了 AutoGen。
    return {
        "plan": plan,
        "rounds": rounds,
        "accepted": accepted,
        "backend": "builtin-debate",
        "model_calls": model_calls,
        "autogen_available": autogen_available(),
        "autogen_enabled": bool(settings.pro_autogen_enabled),
        "max_rounds": rounds_limit,
        "degraded": degraded,
    }


# ─── 6.3 修复回路：审查节点结构化诊断 ─────────────────────────────────


def _extract_json_block(text: str) -> dict | None:
    """宽松提取诊断 JSON；失败时返回 None 由调用方包装为纯文本诊断。"""
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def review_failure(
    agent_type: str,
    description: str,
    error_summary: str,
    files: dict | list | None,
    call_model: Callable[[list[dict]], object],
    model_config=None,
    budget_chars: int = 6000,
) -> dict:
    """编译/静态检查失败后的审查节点：生成结构化修复诊断。

    返回 {"diagnosis", "repair_suggestions", "needs_retry", "backend"}；
    只产出诊断文本，不写任何业务状态——修复动作由 Pro 图的修复回路执行。
    """
    if isinstance(files, dict):
        files_text = "\n".join(f"### {k}\n{str(v)[:budget_chars // 4]}" for k, v in list(files.items())[:5])
    else:
        files_text = json.dumps(files or [], ensure_ascii=False)[:budget_chars]
    instruction = (
        f"Agent 类型：{agent_type}\n"
        f"任务描述：{description}\n"
        f"验证失败摘要：\n{error_summary[:budget_chars]}\n"
        f"相关文件内容（截断）：\n{files_text[:budget_chars]}\n\n"
        '请输出 JSON 诊断：{"diagnosis": "失败根因", "repair_suggestions": ["修复建议"], "needs_retry": true}'
    )

    degraded = ""
    if settings.pro_autogen_enabled and autogen_available() and model_config is not None:
        try:
            from autogen_agentchat.agents import AssistantAgent
            from autogen_agentchat.conditions import MaxMessageTermination

            client = _autogen_model_client(model_config)
            reviewer = AssistantAgent(
                _AUTOGEN_REVIEWER,
                model_client=client,
                system_message="你是审查者。只输出 JSON 诊断，不执行工具，不修改任何系统状态。",
            )
            from autogen_agentchat.teams import RoundRobinGroupChat

            team = RoundRobinGroupChat(
                [reviewer],
                termination_condition=MaxMessageTermination(max_messages=1),
            )
            try:
                result = await team.run(task=instruction)
            finally:
                try:
                    await client.close()
                except Exception as exc:
                    log_swallowed(__name__, "review_failure", exc, level="warning")
            messages = list(getattr(result, "messages", []) or [])
            raw = "\n".join(
                str(getattr(m, "content", ""))
                for m in messages
                if getattr(m, "source", "") == _AUTOGEN_REVIEWER
            )
            data = _extract_json_block(raw) or {}
            return {
                "diagnosis": str(data.get("diagnosis") or raw[:2000]),
                "repair_suggestions": [str(s) for s in (data.get("repair_suggestions") or [])][:10],
                "needs_retry": bool(data.get("needs_retry", True)),
                "backend": "autogen-agentchat",
                "usage": _usage_from_autogen_messages(messages),
                "transcript": _transcript_from_autogen_messages(messages),
                "degraded": "",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[AutoGen] 结构化诊断失败，降级内置审查: {exc}")
            degraded = f"autogen degraded: {type(exc).__name__}: {exc}"[:300]

    out = call_model(
        [
            {"role": "system", "content": "你是审查者。只输出 JSON 诊断，不执行工具，不修改任何系统状态。"},
            {"role": "user", "content": instruction[:budget_chars * 2]},
        ]
    )
    if asyncio.iscoroutine(out):
        out = await out
    raw = str(out or "")
    data = _extract_json_block(raw) or {}
    return {
        "diagnosis": str(data.get("diagnosis") or raw[:2000]),
        "repair_suggestions": [str(s) for s in (data.get("repair_suggestions") or [])][:10],
        "needs_retry": bool(data.get("needs_retry", True)),
        "backend": "builtin-review",
        "model_calls": 1,
        "degraded": degraded,
    }


# ─── CrewAI（7.9：Pro Doc Agent 内部的多阶段文档流水线） ──────────────


def crewai_available() -> bool:
    try:
        import crewai  # noqa: F401
    except Exception:
        return False
    return True


def _slug(text: str) -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-").lower()
    return ascii_part[:40] or "document"


def _generate_document_with_crewai_sync(
    description: str,
    context: str,
    model_config,
    budget_chars: int,
) -> dict:
    """CrewAI Crew（sequential）四阶段流水线，同步执行，调用方包 to_thread。"""
    from crewai import Agent, Crew, Process, Task

    fmt = getattr(model_config, "api_format", "openai_chat")
    api_format = str(getattr(fmt, "value", fmt) or "openai_chat")
    prefix = "anthropic" if api_format == "anthropic_messages" else "openai"
    model_name = model_config.model
    if "/" not in model_name:
        model_name = f"{prefix}/{model_name}"
    llm_kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": model_config.api_key,
        "temperature": 0.2,
    }
    if model_config.base_url:
        llm_kwargs["base_url"] = model_config.base_url
    llm = _crewai_llm(llm_kwargs)

    architect = Agent(
        role="文档架构师",
        goal="根据需求与背景输出清晰的文档提纲",
        backstory="资深技术文档架构师，擅长把模糊需求整理成结构化提纲。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )
    author = Agent(
        role="技术文档作者",
        goal="按提纲输出完整、准确的 Markdown 正文",
        backstory="资深技术文档作者，输出严谨且结构完整。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )
    reviewer = Agent(
        role="文档审查者",
        goal="指出文档结构、准确性与完整性问题",
        backstory="严格的文档审查者，逐条列出问题并给出可执行修改意见。",
        llm=llm,
        verbose=False,
        allow_delegation=False,
    )

    tasks = [
        Task(
            description=f"需求：{description}\n背景：{context}\n请输出文档提纲。",
            expected_output="Markdown 格式的文档提纲",
            agent=architect,
        ),
        Task(
            description="按给定提纲输出完整正文，覆盖提纲全部章节。",
            expected_output="完整 Markdown 正文",
            agent=author,
        ),
        Task(
            description="审查上一阶段的正文，指出结构、准确性与完整性问题。",
            expected_output="分条的审查意见",
            agent=reviewer,
        ),
        Task(
            description="按审查意见修订正文，输出最终 Markdown 文档。",
            expected_output="修订后的最终 Markdown 文档",
            agent=author,
        ),
    ]
    crew = Crew(
        agents=[architect, author, reviewer],
        tasks=tasks,
        process=Process.sequential,
        verbose=False,
    )
    result = crew.kickoff()

    # 阶段状态保存（7.9：Crew/Flow 保存文档阶段状态并支持失败重试）
    stage_outputs: list[str] = []
    for t in tasks:
        out = getattr(t, "output", None)
        stage_outputs.append(str(getattr(out, "raw", "") or ""))
    tu = getattr(result, "token_usage", None)
    usage = {
        "prompt_tokens": int(getattr(tu, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(tu, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(tu, "total_tokens", 0) or 0),
    }
    final = str(getattr(result, "raw", "") or "") or stage_outputs[-1]
    return {
        "final": final,
        "stage_outputs": stage_outputs,
        "usage": usage,
    }


def _crewai_llm(llm_kwargs: dict):
    from crewai import LLM

    try:
        return LLM(**llm_kwargs)
    except TypeError:
        llm_kwargs.pop("temperature", None)
        return LLM(**llm_kwargs)


async def generate_document(
    description: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    filename: str | None = None,
    budget_chars: int = 12000,
    model_config=None,
) -> dict:
    """提纲 → 正文 → 审查 → 修订，输出与 Doc Agent 的 files 契约一致。

    后端选择逻辑与 plan_with_review 相同：``pro_crewai_enabled`` 且依赖可用
    且提供模型配置时走真实 CrewAI Crew；否则走内置四阶段流水线；真实后端
    异常时降级并记录原因。``backend`` 字段只反映实际执行的后端。
    """
    context = (context or "")[:budget_chars]
    path = filename or f"docs/{_slug(description)}.md"

    degraded = ""
    if settings.pro_crewai_enabled and crewai_available() and model_config is not None:
        try:
            raw = await asyncio.to_thread(
                _generate_document_with_crewai_sync, description, context, model_config, budget_chars
            )
        except Exception as exc:  # noqa: BLE001 - CrewAI 故障不阻断主链路
            logger.warning(f"[CrewAI] 流水线执行失败，降级内置四阶段流水线: {exc}")
            degraded = f"crewai degraded: {type(exc).__name__}: {exc}"[:300]
        else:
            final = raw["final"] or raw["stage_outputs"][-1] if raw["stage_outputs"] else raw["final"]
            return {
                "files": {path: final},
                "language": "markdown",
                "pipeline": "crewai",
                "crewai_available": True,
                "crewai_enabled": True,
                "stages": ["outline", "draft", "review", "revise"],
                "stage_outputs": raw["stage_outputs"],
                "review_notes": (raw["stage_outputs"][2] if len(raw["stage_outputs"]) > 2 else "")[:2000],
                "model_calls": 4,
                "usage": raw["usage"],
                "degraded": "",
            }

    async def ask(role: str, body: str) -> str:
        out = call_model(
            [
                {"role": "system", "content": f"你是{role}。只输出 Markdown 内容。"},
                {"role": "user", "content": body[:budget_chars]},
            ]
        )
        if asyncio.iscoroutine(out):
            out = await out
        return str(out or "")

    outline = await ask("文档架构师", f"需求：{description}\n背景：{context}\n请输出文档提纲。")
    draft = await ask("技术文档作者", f"需求：{description}\n提纲：{outline}\n请输出完整正文。")
    review = await ask("文档审查者", f"正文：{draft[:budget_chars]}\n请指出结构、准确性与完整性问题。")
    final = await ask(
        "技术文档作者",
        f"正文：{draft[:budget_chars]}\n审查意见：{review}\n请输出修订后的最终 Markdown 文档。",
    )
    # 与 AutoGen 同理：实际执行的是内置四阶段流水线，CrewAI 仅暴露能力探测。
    return {
        "files": {path: final or draft},
        "language": "markdown",
        "pipeline": "builtin-flow",
        "crewai_available": crewai_available(),
        "crewai_enabled": bool(settings.pro_crewai_enabled),
        "stages": ["outline", "draft", "review", "revise"],
        "stage_outputs": [outline, draft, review, final or draft],
        "review_notes": review[:2000],
        "model_calls": 4,
        "degraded": degraded,
    }
