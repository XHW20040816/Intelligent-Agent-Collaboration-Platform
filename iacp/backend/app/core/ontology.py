"""
Ontology 业务本体层 — 抽取并维护业务概念、术语与层级关系，把知识对齐到业务语义。

职责: 对齐业务。从知识条目/用户输入中抽取业务概念，并与已有概念对齐。
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm_client import chat_completion_with_config, resolve_first_agent_config
from app.models.ontology import OntologyConcept

ALIGN_PROMPT = """你是一个业务本体对齐引擎。给定一段文本和已有的业务概念清单，请找出文本中涉及到的已有概念，返回这些概念的 id 列表。

已有概念清单（id: name - definition）：
{concepts}

只输出 JSON，不要包含 markdown 代码围栏。返回格式：
{"concept_ids": ["...", "..."]}
如果文本没有涉及任何已有概念，返回 {"concept_ids": []}。
"""

EXTRACT_PROMPT = """你是一个业务本体抽取引擎。从给定文本中抽取业务领域概念/术语。

要求：
- 每个概念给出 name、definition、synonyms（同义词数组）、domain。
- 只抽取有明确业务含义的概念，忽略过于宽泛或通用的词。
- 只输出 JSON，不要包含 markdown 代码围栏。

返回格式（严格 JSON）：
{"concepts": [{"name": "...", "definition": "...", "synonyms": ["..."], "domain": "..."}]}
"""


def _parse_json(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


async def _list_all_concepts(db: AsyncSession) -> list[OntologyConcept]:
    result = await db.execute(select(OntologyConcept))
    return list(result.scalars().all())


def _enrich_concept(
    concept: OntologyConcept,
    definition: str,
    synonyms: list[str] | None,
    domain: str,
) -> None:
    """合并有用字段，不覆盖已有信息。"""
    if not concept.definition and definition:
        concept.definition = definition
    if synonyms:
        concept.synonyms = list(set(concept.synonyms or []) | set(synonyms))
    if not concept.domain and domain:
        concept.domain = domain


async def _upsert_concept(
    db: AsyncSession,
    name: str,
    definition: str = "",
    synonyms: list[str] | None = None,
    domain: str = "",
) -> OntologyConcept:
    """并发安全的 upsert。

    "先查后插" 在多 worker 下会撞 name 唯一约束，未捕获的 IntegrityError
    会让整个事务撕裂（文章已入库但概念没对齐）。改为：先在 savepoint 内尝试
    插入，唯一键冲突时回滚 savepoint 并重新查询更新，既原子又不污染外层事务。
    """
    # 快速路径：已存在则直接更新
    result = await db.execute(
        select(OntologyConcept).where(OntologyConcept.name == name)
    )
    concept = result.scalars().first()
    if concept:
        _enrich_concept(concept, definition, synonyms, domain)
        return concept

    # 不存在 → savepoint 内插入，撞唯一键时回退 savepoint 后取回已存在行
    try:
        async with db.begin_nested():
            concept = OntologyConcept(
                name=name,
                definition=definition,
                synonyms=synonyms or [],
                domain=domain,
            )
            db.add(concept)
            await db.flush()
        return concept
    except IntegrityError:
        # 并发的另一个 worker 已插入同名概念；savepoint 回滚后重新查询
        result = await db.execute(
            select(OntologyConcept).where(OntologyConcept.name == name)
        )
        concept = result.scalars().first()
        if concept is None:
            # 极端情况仍查不到，向上抛而不是静默返回无效对象
            raise
        _enrich_concept(concept, definition, synonyms, domain)
        await db.flush()
        return concept


async def extract_and_align(
    db: AsyncSession, article_text: str, runtime_profile: str = "flash"
) -> list[str]:
    """从知识条目文本抽取业务概念 → upsert 概念表 → 返回对齐的概念 id 列表。"""
    if not article_text.strip():
        return []

    model_config = await resolve_first_agent_config(db)
    messages = [
        {"role": "system", "content": EXTRACT_PROMPT},
        {"role": "user", "content": article_text[:4000]},
    ]
    raw = await chat_completion_with_config(
        model_config, messages, temperature=0.2, profile=runtime_profile
    )
    data = _parse_json(raw)

    concept_ids: list[str] = []
    for item in data.get("concepts", []):
        name = (item.get("name") or "").strip()
        if not name:
            continue
        concept = await _upsert_concept(
            db,
            name=name,
            definition=item.get("definition", ""),
            synonyms=item.get("synonyms", []),
            domain=item.get("domain", ""),
        )
        # 新概念在 flush 前 id 为 None，必须先 flush 再回填 concept_ids
        await db.flush()
        concept_ids.append(concept.id)

    await db.commit()
    return concept_ids


async def align_terms(
    db: AsyncSession, text: str, runtime_profile: str = "flash"
) -> list[dict]:
    """把用户输入/知识文本对齐到已有业务概念。"""
    concepts = await _list_all_concepts(db)
    if not concepts:
        return []

    concept_list = "\n".join(
        f"{c.id}: {c.name} - {c.definition or ''}" for c in concepts
    )
    model_config = await resolve_first_agent_config(db)
    prompt = ALIGN_PROMPT.replace("{concepts}", concept_list)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": text[:4000]},
    ]
    raw = await chat_completion_with_config(
        model_config, messages, temperature=0.1, profile=runtime_profile
    )
    data = _parse_json(raw)

    id_map = {c.id: c for c in concepts}
    aligned: list[dict] = []
    for cid in data.get("concept_ids", []):
        concept = id_map.get(cid)
        if concept:
            aligned.append({
                "id": concept.id,
                "name": concept.name,
                "definition": concept.definition,
                "domain": concept.domain,
            })
    return aligned


async def list_concepts(db: AsyncSession) -> list[OntologyConcept]:
    result = await db.execute(
        select(OntologyConcept).order_by(OntologyConcept.name)
    )
    return list(result.scalars().all())


async def register_concept(
    db: AsyncSession,
    name: str,
    definition: str = "",
    synonyms: list[str] | None = None,
    domain: str = "",
    parent_id: str | None = None,
) -> OntologyConcept:
    concept = await _upsert_concept(db, name, definition, synonyms, domain)
    if parent_id:
        concept.parent_id = parent_id
    await db.commit()
    return concept


async def get_ontology_graph(db: AsyncSession) -> dict:
    """返回概念列表及层级关系，供前端绘制本体图。"""
    concepts = await list_concepts(db)
    return {
        "concepts": [
            {
                "id": c.id,
                "name": c.name,
                "definition": c.definition,
                "synonyms": c.synonyms or [],
                "domain": c.domain,
                "parent_id": c.parent_id,
                "relations": c.relations or {},
            }
            for c in concepts
        ]
    }
