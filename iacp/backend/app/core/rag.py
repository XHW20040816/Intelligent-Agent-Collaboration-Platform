"""
RAG 证据层 — 基于 ChromaDB + sentence-transformers。

职责: 找依据。索引子任务执行产物 (代码/测试/文档/审查报告)，
并提供语义检索接口，为上层 LLMWiki / Ontology 提供原始证据。
知识整理由 llm_wiki.py 负责，业务对齐由 ontology.py 负责。
"""
from __future__ import annotations

import os
import threading
# 默认使用国内镜像加速；海外部署时设置环境变量 HF_ENDPOINT= 覆盖
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from sentence_transformers import SentenceTransformer
import chromadb
from chromadb.config import Settings
from app.core.embedding import get_embedding_model

# ─── 模型与客户端 (懒加载单例) ────────────────────────────────────────

_client: "chromadb.PersistentClient | None" = None
_collection: "chromadb.Collection | None" = None
_init_lock = threading.RLock()

COLLECTION_NAME = "iacp_knowledge"
PERSIST_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "chroma_db")


def _get_model() -> SentenceTransformer:
    return get_embedding_model()


def _get_collection() -> chromadb.Collection:
    global _client, _collection
    # 多个请求通过 asyncio.to_thread 并发进入时，Chroma 客户端/集合的初始化必须串行
    with _init_lock:
        if _client is None:
            os.makedirs(PERSIST_DIR, exist_ok=True)
            _client = chromadb.PersistentClient(
                path=PERSIST_DIR,
                settings=Settings(anonymized_telemetry=False),
            )
        if _collection is None:
            _collection = _client.get_or_create_collection(
                name=COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
        return _collection


# ─── 索引 ────────────────────────────────────────────────────────────

async def index_execution_result(
    agent_type: str,
    description: str,
    output: dict,
    task_id: str = "",
) -> str:
    """将子任务执行产物写入知识库（异步安全，encode 在线程池执行）。"""
    import uuid
    import datetime
    import asyncio

    # 构建可检索的文本内容
    text_parts = [f"智能体类型: {agent_type}", f"任务: {description}"]
    for key, val in output.items():
        if isinstance(val, str):
            truncated = val[:3000] if len(val) > 3000 else val
            text_parts.append(f"{key}: {truncated}")
    document = "\n".join(text_parts)

    # 在线程池中执行 CPU 密集的 embedding 编码
    def _encode_and_index():
        model = _get_model()
        collection = _get_collection()
        embedding = model.encode([document], normalize_embeddings=True).tolist()
        doc_id = str(uuid.uuid4())
        collection.add(
            ids=[doc_id],
            embeddings=embedding,
            documents=[document],
            metadatas=[{
                "agent_type": agent_type,
                "description": description[:500],
                "task_id": task_id,
                "keys": ", ".join(output.keys()),
                "indexed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }],
        )
        return doc_id

    return await asyncio.to_thread(_encode_and_index)


# ─── 检索 ────────────────────────────────────────────────────────────

async def search_knowledge(
    query: str,
    top_k: int = 5,
    agent_type_filter: str | None = None,
) -> list[dict]:
    """语义检索知识库（异步安全）。"""

    def _do_search():
        model = _get_model()
        collection = _get_collection()
        if collection.count() == 0:
            return []
        query_embedding = model.encode([query], normalize_embeddings=True).tolist()
        where_filter = {"agent_type": agent_type_filter} if agent_type_filter else None
        results = collection.query(
            query_embeddings=query_embedding,
            n_results=min(top_k, collection.count()),
            where=where_filter,
            include=["documents", "metadatas", "distances"],
        )
        items = []
        if results["ids"] and results["ids"][0]:
            for i in range(len(results["ids"][0])):
                distance = results["distances"][0][i] if results["distances"] else 1.0
                similarity = 1.0 / (1.0 + distance) if distance is not None else 0.0
                items.append({
                    "document": results["documents"][0][i] if results["documents"] else "",
                    "metadata": results["metadatas"][0][i] if results["metadatas"] else {},
                    "score": similarity,
                })
        return items

    import asyncio
    return await asyncio.to_thread(_do_search)


async def retrieve_evidence(
    query: str,
    top_k: int = 5,
    agent_type_filter: str | None = None,
) -> list[dict]:
    """证据检索（找依据）— `search_knowledge` 的语义别名。"""
    return await search_knowledge(query, top_k=top_k, agent_type_filter=agent_type_filter)


def get_recent_evidence(limit: int = 20) -> list[dict]:
    """返回最近入库的 N 条证据（含 id/document/metadata），供 LLMWiki 拉取待整理证据。"""
    collection = _get_collection()
    total = collection.count()
    if total == 0:
        return []

    result = collection.get(
        limit=min(limit, total),
        include=["documents", "metadatas"],
    )
    items = []
    if result["ids"]:
        for i in range(len(result["ids"])):
            items.append({
                "id": result["ids"][i],
                "document": result["documents"][i] if result["documents"] else "",
                "metadata": result["metadatas"][i] if result["metadatas"] else {},
            })

    # 按索引时间倒序，最新证据在前
    items.sort(key=lambda x: x["metadata"].get("indexed_at", ""), reverse=True)
    return items[:limit]


# ─── 管理 ────────────────────────────────────────────────────────────

def get_knowledge_stats() -> dict:
    """获取知识库统计信息。"""
    collection = _get_collection()
    return {
        "total_documents": collection.count(),
        "collection_name": COLLECTION_NAME,
        "persist_dir": PERSIST_DIR,
    }


def clear_knowledge_base() -> int:
    """清空知识库，返回删除的文档数。"""
    global _client, _collection
    with _init_lock:
        count = _get_collection().count()
        if _client is not None:
            _client.delete_collection(COLLECTION_NAME)
        _collection = None
        return count


def list_documents(offset: int = 0, limit: int = 50) -> dict:
    """分页列出知识库中的所有文档。

    Args:
        offset: 偏移量
        limit: 每页数量

    Returns:
        {"total": int, "items": [{"id": str, "document": str, "metadata": dict}, ...]}
    """
    collection = _get_collection()
    total = collection.count()

    if total == 0:
        return {"total": 0, "items": []}

    end = min(offset + limit, total)
    ids = collection.get(ids=None, limit=end)[
        "ids"
    ]  # type: ignore[assignment]

    if not ids or len(ids) <= offset:
        return {"total": total, "items": []}

    page_ids = ids[offset:end]
    result = collection.get(
        ids=page_ids,
        include=["documents", "metadatas"],
    )

    items = []
    if result["ids"]:
        for i in range(len(result["ids"])):
            items.append({
                "id": result["ids"][i],
                "document": result["documents"][i] if result["documents"] else "",
                "metadata": result["metadatas"][i] if result["metadatas"] else {},
            })

    return {"total": total, "items": items}
