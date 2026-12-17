"""
知识库编排器 — 串起知识链路：RAG（找依据）、LLMWiki（整理知识）、
Ontology（对齐业务），并在意图上下文中叠加第四层 Neo4j 图关联
（派生投影、可从 PostgreSQL/事件日志重建）。

供意图解析与 API 统一调用。
"""
from __future__ import annotations

import asyncio
import time

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import llm_wiki, ontology, rag

# RAG 降级熔断：嵌入模型首次加载要下载权重，网络受限时会卡住数分钟。
# 一旦超时，本进程内暂停 RAG 冷却一段时间，后续意图提交不再重复等待。
_rag_blocked_until = 0.0


async def ingest_evidence(
    agent_type: str,
    description: str,
    output: dict,
    task_id: str = "",
    owner_id: str = "",
    node_id: str = "",
) -> str:
    """执行产物自动写入 RAG 证据层（不调 LLM）。

    写入幂等：同一 task 的同一节点（node_id + 描述）重跑会覆盖原证据，
    不会在知识库里堆积内容重复的条目。
    """
    return await rag.index_execution_result(
        agent_type=agent_type,
        description=description,
        output=output,
        task_id=task_id,
        owner_id=owner_id,
        node_id=node_id,
    )


async def organize_pending(
    db: AsyncSession, top_n: int = 10, owner_id: str | None = None,
    runtime_profile: str = "flash",
) -> list:
    """触发 LLMWiki 整理，并对每条新条目做 Ontology 对齐回填 concept_ids。

    owner_id 不为 None 时只整理该用户自己的证据，生成的知识条目也归属该用户。
    runtime_profile="pro" 时模型调用经 LangChain 适配层（方案 7.2）。
    """
    articles = await llm_wiki.organize_articles(
        db, top_n=top_n, owner_id=owner_id, runtime_profile=runtime_profile
    )
    for article in articles:
        text = article.content or article.summary or article.title
        concept_ids = await ontology.extract_and_align(
            db, text, runtime_profile=runtime_profile
        )
        if concept_ids:
            article.concept_ids = concept_ids
    if articles:
        await db.commit()
    return articles


async def pending_evidence_count(
    db: AsyncSession, owner_id: str | None = None, window: int = 30
) -> int:
    """最近 window 条证据里，尚未被任何知识条目引用过的条数。

    "执行即学习"是否该触发整理，就靠这个数判断：Flash 档默认只入证据，
    攒够一批再提炼，避免每条任务都触发一次 LLM 调用。
    只读最近 window 条（与 `llm_wiki.organize_articles` 的 top_n 同源），
    不扫全库——知识库可能很大，这里要的是"够不够触发"而不是精确总量。
    """
    from sqlalchemy import select

    from app.models.knowledge import KnowledgeArticle

    try:
        evidence = await asyncio.to_thread(rag.get_recent_evidence, window, owner_id)
    except Exception as exc:  # noqa: BLE001 - 向量库不可用时视为"没有待整理"
        logger.warning(f"[KnowledgeBase] 读取最近证据失败（视为 0 条待整理）: {exc}")
        return 0
    if not evidence:
        return 0

    known_query = select(KnowledgeArticle.evidence_ids)
    if owner_id is not None:
        known_query = known_query.where(KnowledgeArticle.owner_id == owner_id)
    rows = (await db.execute(known_query)).all()
    known: set[str] = set()
    for row in rows:
        for evidence_id in row[0] or []:
            known.add(str(evidence_id))
    ids = [str(item.get("id") or "") for item in evidence]
    return sum(1 for i in ids if i and i not in known)


async def query(
    user_input: str,
    db: AsyncSession,
    top_k: int = 5,
    owner_id: str | None = None,
    scope=None,
) -> dict:
    """三层事实知识查询：Ontology 对齐 → LLMWiki 取知识 → RAG 找依据。

    第四层 Neo4j 图关联不在这里返回，由 get_context_for_intent 在构建
    意图上下文时叠加，避免把可选图能力耦合进基础查询。

    owner_id 不为 None 时，RAG 证据只取该用户自己的数据；
    scope（KnowledgeScope）额外放开知识条目的项目/团队/公开共享，
    证据层保持严格归属隔离——那里存的是生成代码与配置。

    三层各自独立降级：知识库是"增强项"，任何一层挂掉（embedding 模型没下载
    下来、Chroma 目录被另一个进程锁住、向量库损坏）都只能让这层为空，
    不能把整个"提交需求"失败掉——否则用户会看到"连不上 HuggingFace"
    这种和需求本身毫无关系的报错。
    """
    evidence: list[dict] = []
    global _rag_blocked_until
    if time.monotonic() >= _rag_blocked_until:
        try:
            evidence = await asyncio.wait_for(
                rag.retrieve_evidence(user_input, top_k=top_k, owner_id=owner_id),
                timeout=settings.rag_retrieve_timeout_seconds,
            )
        except (asyncio.TimeoutError, TimeoutError):
            _rag_blocked_until = time.monotonic() + settings.rag_degrade_cooldown_seconds
            logger.warning(
                f"[KnowledgeBase] RAG 检索超时 {settings.rag_retrieve_timeout_seconds}s"
                f"（降级为空，{settings.rag_degrade_cooldown_seconds}s 内跳过 RAG）："
                "嵌入模型可能未缓存"
            )
        except Exception as e:  # noqa: BLE001
            # 任何原因（缺依赖、向量库损坏、模型加载失败）都按同一冷却跳过：
            # RAG 是增强项，不值得让每次提交都重新付一次失败成本。
            _rag_blocked_until = time.monotonic() + settings.rag_degrade_cooldown_seconds
            logger.warning(
                f"[KnowledgeBase] RAG 检索失败（降级为空，"
                f"{settings.rag_degrade_cooldown_seconds}s 内跳过 RAG）: {e}"
            )

    articles: list = []
    try:
        articles = await llm_wiki.search_articles(
            db, user_input, owner_id=owner_id, scope=scope
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[KnowledgeBase] LLMWiki 检索失败（降级为空）: {e}")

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
    owner_id: str | None = None,
    scope=None,
) -> str:
    """为意图解析构建四层上下文（Ontology + LLMWiki + RAG + Neo4j 图关联）。

    owner_id 必须传当前意图的创建者，否则会把别的用户的代码/凭据拼进本次 LLM 提示词。
    scope 为当前用户的 KnowledgeScope：知识条目可含项目/团队共享，证据层仍严格归属隔离。
    """
    result = await query(user_input, db, top_k=3, owner_id=owner_id, scope=scope)
    parts: list[str] = []

    if result["concepts"]:
        names = "; ".join(c["name"] for c in result["concepts"][:5])
        parts.append(f"## 业务概念 (Ontology)\n- {names}")
        # 第四层：Neo4j 图关联。Ontology 只给概念名，图上还能给出这些概念
        # 关联的文章与证据数量，让规划侧知道"已有知识有多深"。
        try:
            from app.pro.extensions import graph_context_for_concepts

            graph = await graph_context_for_concepts(
                [c.get("id") for c in result["concepts"][:5]],
                owner_id=owner_id,
            )
            rows = graph.get("concepts") if graph.get("enabled") else []
            lines = []
            for row in (rows or [])[:3]:
                articles = [a for a in (row.get("articles") or []) if a]
                evidence = int(row.get("evidence_count") or 0)
                if articles or evidence:
                    lines.append(
                        f"- {row.get('name') or row.get('concept_id')}: "
                        f"关联文章 {len(articles)} 篇 / 证据 {evidence} 条"
                    )
            if lines:
                parts.append("## 图关联知识 (Neo4j)\n" + "\n".join(lines))
        except Exception as exc:  # noqa: BLE001 - 图查询失败不阻断解析
            logger.warning(f"[KnowledgeBase] Neo4j 图上下文检索失败（降级为空）: {exc}")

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
