import asyncio
from fastapi import APIRouter, Query, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core import knowledge_base
from app.core import llm_wiki, ontology
from app.core.rag import get_knowledge_stats, search_knowledge, clear_knowledge_base, list_documents
from app.schemas.knowledge import OrganizeRequest, ConceptCreate

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


def _article_to_dict(a) -> dict:
    return {
        "id": a.id,
        "title": a.title,
        "summary": a.summary,
        "content": a.content,
        "tags": a.tags or [],
        "domain": a.domain,
        "evidence_ids": a.evidence_ids or [],
        "concept_ids": a.concept_ids or [],
        "source_count": a.source_count,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


def _concept_to_dict(c) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "definition": c.definition,
        "synonyms": c.synonyms or [],
        "domain": c.domain,
        "parent_id": c.parent_id,
        "relations": c.relations or {},
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


# ─── RAG 证据层（找依据）────────────────────────────────────────────

@router.get("/stats")
async def knowledge_stats():
    """获取知识库统计信息。"""
    return await asyncio.to_thread(get_knowledge_stats)


@router.get("/documents")
async def knowledge_documents(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """分页列出证据层的所有文档。"""
    return await asyncio.to_thread(list_documents, offset, limit)


@router.get("/search")
async def knowledge_search(
    q: str = Query(..., description="查询文本"),
    top_k: int = Query(5, ge=1, le=20),
    agent_type: str | None = Query(None, description="按智能体类型过滤"),
):
    """语义检索证据层（找依据）。"""
    items = await search_knowledge(q, top_k=top_k, agent_type_filter=agent_type)
    return {"query": q, "results": items, "total": len(items)}


@router.post("/clear")
async def knowledge_clear():
    """清空证据层。"""
    count = await asyncio.to_thread(clear_knowledge_base)
    return {"deleted": count}


# ─── LLMWiki 知识整理层 + Ontology 对齐 ─────────────────────────────

@router.post("/organize")
async def knowledge_organize(
    body: OrganizeRequest,
    db: AsyncSession = Depends(get_db),
):
    """触发 LLMWiki 整理证据 + Ontology 对齐，生成结构化知识条目。"""
    try:
        articles = await knowledge_base.organize_pending(db, top_n=body.top_n or 10)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"知识整理失败：{e}")
    return {
        "created": len(articles),
        "articles": [_article_to_dict(a) for a in articles],
    }


@router.get("/articles")
async def knowledge_articles(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """列出知识条目。"""
    data = await llm_wiki.list_articles(db, offset=offset, limit=limit)
    return {"total": data["total"], "items": [_article_to_dict(a) for a in data["items"]]}


@router.get("/articles/{article_id}")
async def knowledge_article_get(article_id: str, db: AsyncSession = Depends(get_db)):
    """获取知识条目详情。"""
    article = await llm_wiki.get_article(db, article_id)
    if not article:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    return _article_to_dict(article)


@router.delete("/articles/{article_id}")
async def knowledge_article_delete(article_id: str, db: AsyncSession = Depends(get_db)):
    """删除知识条目。"""
    ok = await llm_wiki.delete_article(db, article_id)
    if not ok:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    return {"deleted": article_id}


# ─── Ontology 业务本体层（对齐业务）─────────────────────────────────

@router.get("/ontology")
async def knowledge_ontology(db: AsyncSession = Depends(get_db)):
    """获取业务本体概念及层级图。"""
    return await ontology.get_ontology_graph(db)


@router.post("/ontology")
async def knowledge_ontology_create(body: ConceptCreate, db: AsyncSession = Depends(get_db)):
    """手动注册业务概念。"""
    concept = await ontology.register_concept(
        db,
        name=body.name,
        definition=body.definition,
        synonyms=body.synonyms,
        domain=body.domain,
        parent_id=body.parent_id,
    )
    return _concept_to_dict(concept)


# ─── 三层统一查询 ──────────────────────────────────────────────────

@router.get("/query")
async def knowledge_query(
    q: str = Query(..., description="查询文本"),
    top_k: int = Query(5, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
):
    """三层统一查询：Ontology 对齐 → LLMWiki 取知识 → RAG 找依据。"""
    result = await knowledge_base.query(q, db, top_k=top_k)
    return {
        "query": q,
        "concepts": result["concepts"],
        "articles": [_article_to_dict(a) for a in result["articles"]],
        "evidence": result["evidence"],
    }
