"""
LLMWiki 知识整理层 — 用 LLM 把 RAG 证据层检索到的零散执行产物综合成结构化知识条目。

职责: 整理知识。输入若干条原始证据，输出去重/合并/结构化后的 KnowledgeArticle。
"""
from __future__ import annotations

import asyncio
import json
import re

from loguru import logger
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import rag
from app.core.knowledge_quality import content_fingerprint
from app.core.llm_client import chat_completion_with_config, resolve_first_agent_config
from app.core.redis_client import acquire_lock, release_lock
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


_ORGANIZE_LOCK = "knowledge:organize"
_ORGANIZE_TTL = 600  # LLM 调用较慢，锁保活窗口放宽到 10 分钟


async def organize_articles(
    db: AsyncSession, top_n: int = 10, owner_id: str | None = None,
    runtime_profile: str = "flash",
) -> list[KnowledgeArticle]:
    """拉取最近证据 → 过滤已整理的 → LLM 综合成条目 → 落库。

    owner_id 不为 None 时只整理该用户的证据（条目也归属该用户）；
    为 None 表示管理员视角，整理全部证据（生成全局条目）。

    多 worker 下必须串行："读 known_ids → 耗时 LLM → commit" 是典型 check-then-act，
    并发调用会各自生成重复文章。用 Redis 分布式锁覆盖整个临界区，锁内二次读取
    known_ids，确保后进入者能看到前一次已提交的证据并正确跳过。
    """
    lock_name = f"{_ORGANIZE_LOCK}:{owner_id or 'all'}"
    lock_token = await acquire_lock(lock_name, ttl_seconds=_ORGANIZE_TTL, retry_times=0)
    if lock_token is None:
        logger.warning("[LLMWiki] 未获取到整理锁（其它整理正在进行或后端不可用），本次跳过")
        return []

    try:
        return await _organize_locked(db, top_n, owner_id, runtime_profile)
    finally:
        await release_lock(lock_name, lock_token)


async def _organize_locked(
    db: AsyncSession, top_n: int, owner_id: str | None = None,
    runtime_profile: str = "flash",
) -> list[KnowledgeArticle]:
    """已在分布式锁保护下的实际整理逻辑。"""
    evidence = await asyncio.to_thread(rag.get_recent_evidence, top_n, owner_id)
    if not evidence:
        return []

    # 过滤已整理过的证据（只取 evidence_ids 列，避免整表 ORM 加载）
    known_query = select(KnowledgeArticle.evidence_ids)
    if owner_id is not None:
        known_query = known_query.where(KnowledgeArticle.owner_id == owner_id)
    existing_rows = (await db.execute(known_query)).all()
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

    model_config = await resolve_first_agent_config(db, owner_id=owner_id)
    messages = [
        {"role": "system", "content": ORGANIZE_PROMPT},
        {"role": "user", "content": docs},
    ]
    raw = await chat_completion_with_config(
        model_config, messages, temperature=0.3, profile=runtime_profile
    )
    data = _parse_json(raw)

    articles: list[KnowledgeArticle] = []
    evidence_ids = [e["id"] for e in pending]
    for item in data.get("articles", []):
        content = item.get("content", "")
        article = KnowledgeArticle(
            title=item.get("title") or "未命名知识条目",
            summary=item.get("summary", ""),
            content=content,
            tags=item.get("tags", []),
            domain=item.get("domain", ""),
            evidence_ids=evidence_ids,
            concept_ids=[],
            source_count=len(pending),
            owner_id=owner_id,
            # 内容指纹供重复/污染检测使用；可见性默认 private（列默认值），
            # 需要共享时由 owner 显式调 PATCH /knowledge/articles/{id}
            content_hash=content_fingerprint(content),
        )
        db.add(article)
        articles.append(article)

    await db.commit()
    logger.info(f"[LLMWiki] 整理完成，生成 {len(articles)} 条知识条目（owner={owner_id or 'all'}）")
    return articles


async def list_articles(
    db: AsyncSession,
    offset: int = 0,
    limit: int = 50,
    owner_id: str | None = None,
    scope=None,
) -> dict:
    """列出知识条目。

    scope（KnowledgeScope）优先：管理员全量，普通用户按"自己的 + 项目共享 +
    同团队 + 公开"过滤；不传 scope 时退回按 owner_id 的旧口径。
    """
    query = select(KnowledgeArticle)
    count_query = select(func.count(KnowledgeArticle.id))
    clause = scope.clause() if scope is not None else (
        KnowledgeArticle.owner_id == owner_id if owner_id is not None else None
    )
    if clause is not None:
        query = query.where(clause)
        count_query = count_query.where(clause)
    result = await db.execute(
        query.order_by(KnowledgeArticle.created_at.desc()).offset(offset).limit(limit)
    )
    articles = result.scalars().all()
    total = (await db.execute(count_query)).scalar() or 0
    return {"total": total, "items": articles}


async def get_article(
    db: AsyncSession, article_id: str, owner_id: str | None = None, scope=None
) -> KnowledgeArticle | None:
    article = await db.get(KnowledgeArticle, article_id)
    if article is None:
        return None
    if scope is not None:
        return article if scope.allows(article) else None
    # 归属校验：非管理员（owner_id 不为 None）只能取自己的条目
    if owner_id is not None and article.owner_id != owner_id:
        return None
    return article


async def delete_article(
    db: AsyncSession, article_id: str, owner_id: str | None = None, scope=None
) -> bool:
    """删除条目：只有条目所有者与管理员能删（共享可见不等于可删）。"""
    article = await get_article(db, article_id, owner_id=owner_id, scope=scope)
    if not article:
        return False
    if scope is not None and not scope.is_admin:
        if not article.owner_id or article.owner_id != scope.uid:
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


async def search_articles(
    db: AsyncSession, q: str, limit: int = 20, owner_id: str | None = None, scope=None
) -> list[KnowledgeArticle]:
    """按关键词匹配标题/摘要，返回相关知识条目；无命中时回退到最近条目。

    scope 不为 None 时按 ACL 过滤（自己的 + 项目共享 + 同团队 + 公开）；
    否则退回 owner_id 口径的归属隔离。
    """
    terms = _query_terms(q)
    clause = scope.clause() if scope is not None else (
        KnowledgeArticle.owner_id == owner_id if owner_id is not None else None
    )
    if terms:
        conditions = []
        for term in terms:
            like = f"%{term}%"
            conditions.extend([
                KnowledgeArticle.title.like(like),
                KnowledgeArticle.summary.like(like),
            ])
        stmt = select(KnowledgeArticle).where(or_(*conditions))
        if clause is not None:
            stmt = stmt.where(clause)
        result = await db.execute(
            stmt.order_by(KnowledgeArticle.created_at.desc()).limit(limit)
        )
        matched = result.scalars().all()
        if matched:
            return matched

    # LLMWiki 层兜底：返回最近整理的条目，避免事实知识查询退化为只有 RAG
    stmt = select(KnowledgeArticle)
    if clause is not None:
        stmt = stmt.where(clause)
    fallback = await db.execute(
        stmt.order_by(KnowledgeArticle.created_at.desc()).limit(min(limit, 5))
    )
    return fallback.scalars().all()
