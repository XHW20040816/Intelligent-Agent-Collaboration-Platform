"""Pro 三项扩展：Neo4j 只读图投影、AutoGen 规划审查、CrewAI 文档流水线。

约束（对应实施方案 7.7 / 7.8 / 7.9）：
- 依赖未安装或未启用时一律"隔离并跳过"，主链路不受影响；
- 不直接修改 Task/SubTask/Checkpoint，只返回结构化结果；
- 所有外部写入使用稳定业务 ID 幂等 MERGE，可从事件全量重建。
"""
from __future__ import annotations

import asyncio
import re
from typing import Callable

from loguru import logger

from app.config import settings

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
        except Exception:
            pass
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
                "MERGE (a:KnowledgeArticle {article_id: $article_id}) "
                "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
                "MERGE (c)-[:DESCRIBED_BY]->(a)",
                article_id=str(payload["article_id"]),
                concept_id=str(concept_id),
                owner_id=payload.get("owner_id"),
            )
        if payload.get("evidence_id"):
            await tx.run(
                "MERGE (e:Evidence {evidence_id: $evidence_id}) "
                "MERGE (c:Concept {concept_id: $concept_id, owner_id: $owner_id}) "
                "MERGE (c)-[:SUPPORTED_BY]->(e)",
                evidence_id=str(payload["evidence_id"]),
                concept_id=str(concept_id),
                owner_id=payload.get("owner_id"),
            )
        if payload.get("project_id"):
            await tx.run(
                "MERGE (p:Project {project_id: $project_id}) "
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


# ─── AutoGen ──────────────────────────────────────────────────────────

def autogen_available() -> bool:
    try:
        import autogen  # noqa: F401
    except Exception:
        return False
    return True


async def plan_with_review(
    topic: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    max_rounds: int | None = None,
    budget_chars: int = 12000,
) -> dict:
    """规划者/审查者有限轮讨论；只返回结构化方案，不写业务状态。"""
    rounds_limit = max(1, min(max_rounds or settings.pro_autogen_max_rounds, 5))
    context = (context or "")[:budget_chars]

    async def ask(role: str, body: str) -> str:
        messages = [
            {"role": "system", "content": f"你是{role}。只输出结论，不执行工具，不修改任何系统状态。"},
            {"role": "user", "content": body[:budget_chars]},
        ]
        out = call_model(messages)
        if asyncio.iscoroutine(out):
            out = await out
        return str(out or "")

    plan = await ask("任务规划者", f"需求：{topic}\n背景：{context}\n请给出分阶段可执行方案。")
    rounds = 0
    accepted = False
    for _ in range(rounds_limit):
        review = await ask(
            "审查者",
            f"需求：{topic}\n方案：{plan}\n请指出缺口并给出结论；可接受时输出 APPROVED。",
        )
        rounds += 1
        if "APPROVED" in review.upper() or "通过" in review:
            accepted = True
            break
        plan = await ask(
            "任务规划者",
            f"原方案：{plan}\n审查意见：{review}\n请提交修订后的完整方案。",
        )
    # 当前实现始终走内置的「规划—审查—修订」确定性流程；autogen 仅作为
    # 可选依赖能力探测结果暴露，不能因为装了包就谎报实际使用了 AutoGen。
    return {
        "plan": plan,
        "rounds": rounds,
        "accepted": accepted,
        "backend": "builtin-debate",
        "autogen_available": autogen_available(),
        "autogen_enabled": bool(settings.pro_autogen_enabled),
        "max_rounds": rounds_limit,
    }


# ─── CrewAI ───────────────────────────────────────────────────────────

def crewai_available() -> bool:
    try:
        import crewai  # noqa: F401
    except Exception:
        return False
    return True


def _slug(text: str) -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-").lower()
    return ascii_part[:40] or "document"


async def generate_document(
    description: str,
    context: str,
    call_model: Callable[[list[dict]], object],
    filename: str | None = None,
    budget_chars: int = 12000,
) -> dict:
    """提纲 → 正文 → 审查 → 修订，输出与 Doc Agent 的 files 契约一致。"""
    context = (context or "")[:budget_chars]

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
    path = filename or f"docs/{_slug(description)}.md"
    # 与 AutoGen 同理：实际执行的是内置四阶段流水线，CrewAI 仅暴露能力探测。
    return {
        "files": {path: final or draft},
        "language": "markdown",
        "pipeline": "builtin-flow",
        "crewai_available": crewai_available(),
        "crewai_enabled": bool(settings.pro_crewai_enabled),
        "stages": ["outline", "draft", "review", "revise"],
        "review_notes": review[:2000],
    }
