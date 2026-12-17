import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_user
from app.core import knowledge_acl, knowledge_base, knowledge_quality, llm_wiki, ontology
from app.core.audit import record
from app.core.rag import clear_knowledge_base, get_knowledge_stats, list_documents, search_knowledge
from app.core.submit_limits import check_submit_quota
from app.core.time_utils import iso_utc
from app.schemas.knowledge import ArticleVisibilityUpdate, ConceptCreate, OrganizeRequest

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


@router.get("/graph/concepts/{concept_id}")
async def trace_concept_graph(
    concept_id: str,
    request: Request,
    depth: int = Query(3, ge=1, le=5),
):
    """Pro 知识图多跳查询：概念 → 文章 → 证据 → 子任务 → 项目。

    Neo4j 未启用时返回 enabled=false 的空结果，主链路不受影响。
    """
    user = require_user(request)
    from app.pro.extensions import trace_concept

    return await trace_concept(
        concept_id,
        depth=depth,
        owner_id=user.get("id"),
        allow_all=user.get("role") == "admin",
    )


@router.get("/graph/related")
async def related_concepts_graph(
    request: Request,
    concept_a: str = Query(...),
    concept_b: str = Query(...),
    depth: int = Query(4, ge=1, le=5),
):
    """两个业务概念之间经知识与证据形成的关联路径（方案 7.7 查询 2）。"""
    user = require_user(request)
    from app.pro.extensions import related_concepts

    return await related_concepts(
        concept_a,
        concept_b,
        depth=depth,
        owner_id=user.get("id"),
        allow_all=user.get("role") == "admin",
    )


@router.get("/graph/projects/{project_id}")
async def project_concepts_graph(project_id: str, request: Request):
    """项目产物涉及的概念及其知识来源（方案 7.7 查询 3）。"""
    user = require_user(request)
    from app.pro.extensions import project_concepts

    return await project_concepts(
        project_id,
        owner_id=user.get("id"),
        allow_all=user.get("role") == "admin",
    )


@router.get("/graph/tasks/{task_id}")
async def task_graph_view(task_id: str, request: Request):
    """任务执行血缘：Task → SubTask → Agent / File（Neo4j 执行图）。"""
    user = require_user(request)
    from app.pro.extensions import task_graph

    return await task_graph(
        task_id,
        owner_id=user.get("id"),
        allow_all=user.get("role") == "admin",
    )


@router.get("/graph/files/impact")
async def file_impact_view(request: Request, path: str = Query(...)):
    """文件影响面：哪些任务/节点改过这个文件，用于修复范围判断。"""
    user = require_user(request)
    from app.pro.extensions import file_impact

    return await file_impact(
        path,
        owner_id=user.get("id"),
        allow_all=user.get("role") == "admin",
    )


@router.post("/graph/rebuild")
async def rebuild_graph_projection(request: Request):
    """从 PostgreSQL 全量重建 Neo4j 图投影（方案 11.5），仅管理员。"""
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可重建图投影")
    from app.pro.extensions import rebuild_graph_projection

    return await rebuild_graph_projection()



def _audit_kwargs(user: dict) -> dict:
    """record() 的 actor 三元组；避免每个端点重复展开。"""
    return {
        "actor_id": str(user.get("id") or ""),
        "actor_name": str(user.get("username") or ""),
        "actor_role": str(user.get("role") or ""),
    }


def _owner_scope(request: Request) -> str | None:
    """知识库归属范围：普通用户只能访问自己的数据，管理员返回 None 表示全量。

    证据层存的是任务产物（生成代码、配置、可能含凭据），必须按归属隔离，
    否则任意登录用户都能读到其他人的项目内容。
    """
    user = require_user(request)
    return None if user.get("role") == "admin" else user.get("id")


async def _visibility_scope(request: Request, db: AsyncSession):
    """知识条目的可见范围（项目/团队/公开共享）；管理员为全量。"""
    user = require_user(request)
    return await knowledge_acl.build_scope(db, user)


def _article_to_dict(a, user: dict | None = None) -> dict:
    """知识条目序列化。

    ``can_manage`` 由服务端直接算好给前端用：列表里混有别人共享的条目，
    前端若自己猜"是不是我的"只能靠 owner_id，而用户 id 不该下发给普通用户。
    """
    is_admin = bool(user and user.get("role") == "admin")
    owner_id = getattr(a, "owner_id", None)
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
        "visibility": getattr(a, "visibility", "private") or "private",
        "project_id": getattr(a, "project_id", None),
        "team_id": getattr(a, "team_id", None),
        "can_manage": is_admin or bool(user and owner_id and owner_id == user.get("id")),
        "created_at": iso_utc(a.created_at),
        "updated_at": iso_utc(a.updated_at),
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
        "created_at": iso_utc(c.created_at),
    }


# ─── RAG 证据层（找依据）────────────────────────────────────────────

@router.get("/stats")
async def knowledge_stats(request: Request):
    """获取知识库统计信息（普通用户只统计自己的证据）。"""
    return await asyncio.to_thread(get_knowledge_stats, _owner_scope(request))


@router.get("/documents")
async def knowledge_documents(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """分页列出证据层的文档（按归属过滤）。"""
    return await asyncio.to_thread(
        list_documents, offset, limit, _owner_scope(request)
    )


@router.get("/search")
async def knowledge_search(
    request: Request,
    q: str = Query(..., description="查询文本"),
    top_k: int = Query(5, ge=1, le=20),
    agent_type: str | None = Query(None, description="按智能体类型过滤"),
):
    """语义检索证据层（找依据），只检索自己的证据。"""
    items = await search_knowledge(
        q, top_k=top_k, agent_type_filter=agent_type, owner_id=_owner_scope(request)
    )
    return {"query": q, "results": items, "total": len(items)}


@router.post("/clear")
async def knowledge_clear(request: Request, db: AsyncSession = Depends(get_db)):
    """清空证据层（仅管理员）。

    clear_knowledge_base 删除的是整个 collection——包含所有用户的证据数据，
    而证据层存的是任务产物（生成代码、配置、可能含凭据）。这是一次
    不可逆的全库破坏性操作，必须收紧到管理员，不能只要求登录。
    """
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可清空知识库证据层")
    count = await asyncio.to_thread(clear_knowledge_base)
    await record(
        db,
        **_audit_kwargs(user),
        action="POST knowledge.clear",
        target_type="knowledge",
        target_id="evidence",
        detail={"deleted": count},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {"deleted": count}


# ─── LLMWiki 知识整理层 + Ontology 对齐 ─────────────────────────────

@router.post("/organize")
async def knowledge_organize(
    body: OrganizeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """触发 LLMWiki 整理证据 + Ontology 对齐，生成结构化知识条目。

    普通用户只整理自己的证据（条目归属自己）；管理员整理全量（条目为全局）。
    每次调用最多对 top_n 条证据发真实 LLM 请求，因此与其他成本入口一样
    按用户做提交额度限制。
    """
    user = require_user(request)
    await check_submit_quota(user["id"], "organize")
    try:
        articles = await knowledge_base.organize_pending(
            db, top_n=body.top_n or 10, owner_id=_owner_scope(request)
        )
    except Exception as _exc:  # noqa: BLE001 - 详细原因只进服务端日志
        from loguru import logger

        logger.exception("[Knowledge] 知识整理失败")
        raise HTTPException(status_code=400, detail="知识整理失败，请稍后重试") from _exc
    await record(
        db,
        **_audit_kwargs(user),
        action="POST knowledge.organize",
        target_type="knowledge",
        target_id="articles",
        detail={"created": len(articles), "owner_id": _owner_scope(request) or ""},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {
        "created": len(articles),
        "articles": [_article_to_dict(a, user) for a in articles],
    }


@router.get("/articles")
async def knowledge_articles(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """列出知识条目（自己的 + 项目共享 + 同团队 + 公开）。"""
    user = require_user(request)
    scope = await knowledge_acl.build_scope(db, user)
    data = await llm_wiki.list_articles(
        db, offset=offset, limit=limit, scope=scope
    )
    return {
        "total": data["total"],
        "items": [_article_to_dict(a, user) for a in data["items"]],
    }


@router.get("/articles/{article_id}")
async def knowledge_article_get(
    article_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """获取知识条目详情（不可见与不存在统一返回 404）。"""
    user = require_user(request)
    scope = await knowledge_acl.build_scope(db, user)
    article = await llm_wiki.get_article(db, article_id, scope=scope)
    if not article:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    return _article_to_dict(article, user)


@router.patch("/articles/{article_id}")
async def knowledge_article_visibility(
    article_id: str,
    body: ArticleVisibilityUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """调整知识条目可见性（仅条目所有者与管理员）。

    project 维度按项目所有权 + project_acls 判定成员；team 维度按独立
    team_id 判定，普通用户只能共享给本人所属团队。
    """
    user = require_user(request)
    scope = await knowledge_acl.build_scope(db, user)
    article = await llm_wiki.get_article(db, article_id, scope=scope)
    if not article:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    if not await knowledge_acl.can_manage(db, article, user):
        raise HTTPException(status_code=403, detail="仅条目所有者可修改可见范围")
    try:
        updated = await knowledge_acl.set_visibility(
            db, article, user, body.visibility, body.project_id, body.team_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    await record(
        db,
        **_audit_kwargs(user),
        action="PATCH knowledge.article.visibility",
        target_type="knowledge",
        target_id=article_id,
        detail={
            "visibility": updated.visibility,
            "project_id": updated.project_id or "",
            "team_id": updated.team_id or "",
        },
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return _article_to_dict(updated, user)


@router.delete("/articles/{article_id}")
async def knowledge_article_delete(
    article_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """删除知识条目（仅限自己的条目）。"""
    user = require_user(request)
    scope = await _visibility_scope(request, db)
    # 先读一次：审计日志要记标题，而 delete_article 之后再查就没了。
    article = await llm_wiki.get_article(db, article_id, scope=scope)
    ok = await llm_wiki.delete_article(db, article_id, scope=scope)
    if not ok:
        # 存在但不可删除（共享条目）与不存在统一 404，不泄露资源存在性
        raise HTTPException(status_code=404, detail="知识条目不存在")
    await record(
        db,
        **_audit_kwargs(user),
        action="DELETE knowledge.article",
        target_type="knowledge",
        target_id=article_id,
        detail={"title": article.title if article else "", "owner_id": _owner_scope(request) or ""},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {"deleted": article_id}


@router.get("/quality")
async def knowledge_quality_report(
    request: Request,
    limit: int = Query(500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
):
    """知识质量报告：重复、空壳、超短、可疑指令与疑似密钥。

    只读统计，不自动删除用户数据；普通用户只看到自己可见范围内的条目。
    ``limit`` 是单次扫描条目上限（按创建时间倒序），报告里的 ``scanned``
    给出实际扫描数，避免一次请求把整张表读进内存。
    """
    scope = await _visibility_scope(request, db)
    return await knowledge_quality.quality_report(db, scope, limit=limit)


# ─── Ontology 业务本体层（对齐业务）─────────────────────────────────

@router.get("/ontology")
async def knowledge_ontology(request: Request, db: AsyncSession = Depends(get_db)):
    """获取业务本体概念及层级图（登录用户可读的全局业务词典）。"""
    require_user(request)
    return await ontology.get_ontology_graph(db)


@router.post("/ontology")
async def knowledge_ontology_create(
    body: ConceptCreate, request: Request, db: AsyncSession = Depends(get_db)
):
    """手动注册业务概念。

    本体是全局业务词典，所有用户的 Agent 都会读到；只允许 admin 修改，
    避免业务管理员写入带指令的“概念定义”影响所有人的 system prompt。
    """
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅系统管理员可以修改业务本体")
    concept = await ontology.register_concept(
        db,
        name=body.name,
        definition=body.definition,
        synonyms=body.synonyms,
        domain=body.domain,
        parent_id=body.parent_id,
    )
    await record(
        db,
        **_audit_kwargs(user),
        action="POST knowledge.concept",
        target_type="knowledge",
        target_id=concept.id,
        detail={"name": body.name, "domain": body.domain, "parent_id": body.parent_id or ""},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return _concept_to_dict(concept)


# ─── 事实知识统一查询（前三层） ─────────────────────────────────────

@router.get("/query")
async def knowledge_query(
    request: Request,
    q: str = Query(..., description="查询文本"),
    top_k: int = Query(5, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
):
    """事实知识查询：Ontology 对齐 → LLMWiki 取知识 → RAG 找依据（按归属过滤）。

    知识条目按 ACL（项目/团队/公开）取；证据层仍只取本人数据。
    只返回前三层事实知识；第四层 Neo4j 图关联由意图解析
    （knowledge_base.get_context_for_intent）自动叠加，不在本接口返回。
    """
    user = require_user(request)
    scope = await knowledge_acl.build_scope(db, user)
    result = await knowledge_base.query(
        q, db, top_k=top_k, owner_id=_owner_scope(request), scope=scope
    )
    return {
        "query": q,
        "concepts": result["concepts"],
        "articles": [_article_to_dict(a, user) for a in result["articles"]],
        "evidence": result["evidence"],
    }
