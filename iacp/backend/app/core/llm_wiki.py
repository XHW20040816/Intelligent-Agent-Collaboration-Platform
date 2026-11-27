"""
LLMWiki 知识整理层 — 用 LLM 把 RAG 证据层检索到的零散执行产物综合成结构化知识条目。

职责: 整理知识。输入若干条原始证据，输出去重/合并/结构化后的 KnowledgeArticle。
"""
from __future__ import annotations

import asyncio
import json
import re

from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from loguru import logger

from app.core import rag
from app.core.llm_client import chat_completion_with_config, resolve_first_agent_config
from app.models.knowledge import KnowledgeArticle

ORGANIZE_PROMPT = """你是一个知识整理引擎。下面是若干条软件开发执行产物（证据），请把它们综合、去重、合并成若干条结构化的知识条目。

要求：
- 合并相似或重复的内容，提炼出可复用的知识点。
- 每个条目给出标题 title、一句话摘要 summary、完整内容 content、标签 tags（字符串数组）、所属领域 domain（如 web_backend / data_engineering / devops / mobile_app / api_design，无法判断时用 software_engineering）。
- 只输出 JSON，不要包含 markdown 代码围栏。

返回格式（严格 JSON）：
{
  "articles": [
    {"title": "...", "summary": "...", "content": "...", "tags": ["..."], "domain": "..."}
  ]
}
"""


def _parse_json(raw: str) -> dict:
    """剥离 markdown 代码围栏后解析 JSON（与 intent_parser 保持一致）。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


async def organize_articles(db: AsyncSession, top_n: int = 10) -> list[KnowledgeArticle]:
    """拉取最近证据 → 过滤已整理的 → LLM 综合成条目 → 落库。"""
    evidence = await asyncio.to_thread(rag.get_recent_evidence, top_n)
    if not evidence:
        return []

    # 过滤已整理过的证据（只取 evidence_ids 列，避免整表 ORM 加载）
    existing_rows = (await db.execute(select(KnowledgeArticle.evidence_ids))).all()
    known_ids: set[str] = set()
    for row in existing_rows:
        for eid in (row[0] or []):
            known_ids.add(eid)

    pending = [e for e in evidence if e["id"] not in known_ids]
    if not pending:
        return []

    docs = "\n\n---\n\n".join(
        f"[证据 {e['id'][:8]}] {e['document']}" for e in pending
    )

    model_config = await resolve_first_agent_config(db)
    messages = [
        {"role": "system", "content": ORGANIZE_PROMPT},
        {"role": "user", "content": docs},
    ]
    raw = await chat_completion_with_config(model_config, messages, temperature=0.3)
    data = _parse_json(raw)

    articles: list[KnowledgeArticle] = []
    evidence_ids = [e["id"] for e in pending]
    for item in data.get("articles", []):
        article = KnowledgeArticle(
            title=item.get("title") or "未命名知识条目",
            summary=item.get("summary", ""),
            content=item.get("content", ""),
            tags=item.get("tags", []),
            domain=item.get("domain", ""),
            evidence_ids=evidence_ids,
            concept_ids=[],
            source_count=len(pending),
        )
        db.add(article)
        articles.append(article)

    await db.commit()
    logger.info(f"[LLMWiki] 整理完成，生成 {len(articles)} 条知识条目")
    return articles


async def list_articles(db: AsyncSession, offset: int = 0, limit: int = 50) -> dict:
    result = await db.execute(
        select(KnowledgeArticle)
        .order_by(KnowledgeArticle.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    articles = result.scalars().all()
    total = (await db.execute(select(func.count(KnowledgeArticle.id)))).scalar() or 0
    return {"total": total, "items": articles}


async def get_article(db: AsyncSession, article_id: str) -> KnowledgeArticle | None:
    return await db.get(KnowledgeArticle, article_id)


async def delete_article(db: AsyncSession, article_id: str) -> bool:
    article = await db.get(KnowledgeArticle, article_id)
    if not article:
        return False
    await db.delete(article)
    await db.commit()
    return True


def _query_terms(q: str) -> list[str]:
    """把查询拆成关键词；中文额外生成 2-gram，避免整句 LIKE 永远匹配不到。"""
    terms = [
        t for t in re.split(r"[^\w\u4e00-\u9fff]+", q or "")
        if len(t) >= 2
    ]
    for seq in re.findall(r"[\u4e00-\u9fff]{2,}", q or ""):
        terms.extend(seq[i:i + 2] for i in range(len(seq) - 1))
    seen: set[str] = set()
    unique: list[str] = []
    for t in terms:
        if t not in seen:
            seen.add(t)
            unique.append(t)
    return unique[:8] or ([q] if q else [])


async def search_articles(db: AsyncSession, q: str, limit: int = 20) -> list[KnowledgeArticle]:
    """按关键词匹配标题/摘要，返回相关知识条目；无命中时回退到最近条目。"""
    terms = _query_terms(q)
    if terms:
        conditions = []
        for term in terms:
            like = f"%{term}%"
            conditions.extend([
                KnowledgeArticle.title.like(like),
                KnowledgeArticle.summary.like(like),
            ])
        result = await db.execute(
            select(KnowledgeArticle)
            .where(or_(*conditions))
            .order_by(KnowledgeArticle.created_at.desc())
            .limit(limit)
        )
        matched = result.scalars().all()
        if matched:
            return matched

    # LLMWiki 层兜底：返回最近整理的条目，避免三层查询退化为只有 RAG
    fallback = await db.execute(
        select(KnowledgeArticle)
        .order_by(KnowledgeArticle.created_at.desc())
        .limit(min(limit, 5))
    )
    return fallback.scalars().all()
