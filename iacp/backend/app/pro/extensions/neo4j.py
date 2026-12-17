"""`extensions` 的 neo4j 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

from loguru import logger

from app.config import settings
from app.core.observability import log_swallowed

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
