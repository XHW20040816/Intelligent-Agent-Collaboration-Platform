"""第九轮：知识库跨用户隔离 + 入库脱敏 回归测试。"""
import sys
from contextlib import nullcontext

import chromadb
import numpy as np
import pytest
from sqlalchemy import delete

sys.path.insert(0, ".")

from app.core import rag, llm_wiki  # noqa: E402
from app.models.knowledge import KnowledgeArticle  # noqa: E402


class _FakeModel:
    """固定维度的假 embedding 模型，避免测试加载真实 sentence-transformers。"""

    DIM = 8

    def encode(self, texts, normalize_embeddings=True):
        vectors = []
        for text in texts:
            vec = np.zeros(self.DIM, dtype="float32")
            for i, ch in enumerate(text[:64]):
                vec[i % self.DIM] += ord(ch)
            norm = float(np.linalg.norm(vec)) or 1.0
            vectors.append(vec / norm)
        return np.array(vectors)


@pytest.fixture()
def ephemeral_rag(monkeypatch):
    """把 RAG 换成内存集合并短路文件锁，测试之间互不干扰。"""
    import uuid

    client = chromadb.EphemeralClient()
    name = f"test_knowledge_{uuid.uuid4().hex[:8]}"
    collection = client.create_collection(
        name=name,
        metadata={"hnsw:space": "cosine"},
    )
    model = _FakeModel()
    monkeypatch.setattr(rag, "_get_collection", lambda: collection)
    monkeypatch.setattr(rag, "_get_model", lambda: model)
    monkeypatch.setattr(rag, "_cross_process_lock", lambda *a, **k: nullcontext())
    yield collection
    try:
        client.delete_collection(name)
    except Exception:
        pass


def test_redact_secrets_masks_credentials():
    text = (
        "DB_PASSWORD=SuperSecret123\n"
        "API_KEY=sk-live-abcdef123456\n"
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456\n"
        "host=localhost"
    )
    masked = rag.redact_secrets(text)
    assert "SuperSecret123" not in masked
    assert "sk-live-abcdef123456" not in masked
    assert "abcdefghijklmnopqrstuvwxyz123456" not in masked
    # 键名与非敏感内容保留，便于检索语义
    assert "DB_PASSWORD" in masked
    assert "host=localhost" in masked


@pytest.mark.asyncio
async def test_evidence_index_is_redacted_and_owned(ephemeral_rag):
    await rag.index_execution_result(
        agent_type="code_agent",
        description="用户A的订单系统",
        output={"files": {"backend/.env": "DB_PASSWORD=SuperSecret123"}},
        task_id="task-a",
        owner_id="userA",
    )

    docs = rag.list_documents(0, 50, owner_id="userA")
    assert docs["total"] == 1
    stored = docs["items"][0]
    assert stored["metadata"]["owner_id"] == "userA"
    assert "SuperSecret123" not in stored["document"]
    assert "***REDACTED***" in stored["document"]


@pytest.mark.asyncio
async def test_evidence_is_not_visible_to_other_user(ephemeral_rag):
    await rag.index_execution_result(
        agent_type="code_agent",
        description="A 的私有产物",
        output={"code": "print('a')"},
        task_id="task-a",
        owner_id="userA",
    )

    assert rag.list_documents(0, 50, owner_id="userB")["total"] == 0
    assert rag.get_knowledge_stats("userB")["total_documents"] == 0
    assert rag.get_recent_evidence(10, owner_id="userB") == []

    leaked = await rag.search_knowledge("私有产物", top_k=5, owner_id="userB")
    assert leaked == []
    own = await rag.search_knowledge("私有产物", top_k=5, owner_id="userA")
    assert len(own) == 1

    # 管理员（owner_id=None）仍可看到全部
    assert rag.list_documents(0, 50, owner_id=None)["total"] == 1


@pytest.mark.asyncio
async def test_article_ownership_enforced():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.config import settings

    # 独立引擎 + NullPool：避免复用其它用例遗留的、绑定在已关闭事件循环上的连接
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    article_id = "test-article-owner-1"
    try:
        async with session_factory() as db:
            await db.execute(delete(KnowledgeArticle).where(KnowledgeArticle.id == article_id))
            db.add(
                KnowledgeArticle(
                    id=article_id,
                    title="A 的知识条目",
                    summary="私有",
                    content="私有内容",
                    tags=[],
                    evidence_ids=[],
                    concept_ids=[],
                    source_count=1,
                    owner_id="userA",
                )
            )
            await db.commit()

            try:
                assert await llm_wiki.get_article(db, article_id, owner_id="userB") is None
                assert await llm_wiki.get_article(db, article_id, owner_id="userA") is not None
                assert await llm_wiki.delete_article(db, article_id, owner_id="userB") is False
                # 越权删除失败后条目仍在
                assert await llm_wiki.get_article(db, article_id, owner_id="userA") is not None
                # 管理员可见
                assert await llm_wiki.get_article(db, article_id, owner_id=None) is not None

                listed_b = await llm_wiki.list_articles(db, owner_id="userB")
                assert all(a.id != article_id for a in listed_b["items"])
            finally:
                await db.execute(
                    delete(KnowledgeArticle).where(KnowledgeArticle.id == article_id)
                )
                await db.commit()
    finally:
        await engine.dispose()
