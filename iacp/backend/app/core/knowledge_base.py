"""
知识库编排器 — 串起三层：RAG（找依据）、LLMWiki（整理知识）、Ontology（对齐业务）。

供意图解析与 API 统一调用。
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from loguru import logger

from app.core import rag, llm_wiki, ontology


async def ingest_evidence(
    agent_type: str,
    description: str,
    output: dict,
    task_id: str = "",
) -> str:
    """执行产物自动写入 RAG 证据层（不调 LLM）。"""
    return await rag.index_execution_result(
        agent_type=agent_type,
        description=description,
        output=output,
        task_id=task_id,
    )


async def organize_pending(db: AsyncSession, top_n: int = 10) -> list:
    """触发 LLMWiki 整理，并对每条新条目做 Ontology 对齐回填 concept_ids。"""
    articles = await llm_wiki.organize_articles(db, top_n=top_n)
    for article in articles:
        text = article.content or article.summary or article.title
        concept_ids = await ontology.extract_and_align(db, text)
        if concept_ids:
            article.concept_ids = concept_ids
    if articles:
        await db.commit()
    return articles


async def query(user_input: str, db: AsyncSession, top_k: int = 5) -> dict:
    """三层统一查询：Ontology 对齐 → LLMWiki 取知识 → RAG 找依据。"""
    evidence = await rag.retrieve_evidence(user_input, top_k=top_k)
    articles = await llm_wiki.search_articles(db, user_input)

    # Ontology 对齐依赖 LLM，失败时降级为空，不影响 RAG / LLMWiki 结果
    concepts: list[dict] = []
    try:
        concepts = await ontology.align_terms(db, user_input)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[KnowledgeBase] Ontology 对齐失败（降级为空）: {e}")

    return {"concepts": concepts, "articles": articles, "evidence": evidence}


async def get_context_for_intent(
    user_input: str,
    db: AsyncSession,
    max_chars: int = 1500,
) -> str:
    """为意图解析构建三层上下文（Ontology 概念 + LLMWiki 知识 + RAG 证据）。"""
    result = await query(user_input, db, top_k=3)
    parts: list[str] = []

    if result["concepts"]:
        names = "; ".join(c["name"] for c in result["concepts"][:5])
        parts.append(f"## 业务概念 (Ontology)\n- {names}")

    if result["articles"]:
        parts.append("## 整理后的知识 (LLMWiki)")
        for a in result["articles"][:3]:
            title = a.title
            body = (a.summary or a.content or "").replace("\n", " ")[:300]
            parts.append(f"- {title}: {body}")

    if result["evidence"]:
        parts.append("## 原始依据 (RAG)")
        for e in result["evidence"][:3]:
            meta = e.get("metadata", {})
            body = e.get("document", "").replace("\n", " ")[:300]
            parts.append(
                f"- [{meta.get('agent_type', 'unknown')}] {meta.get('description', '')} {body}"
            )

    ctx = "\n".join(parts)
    return ctx[:max_chars] if ctx else ""
