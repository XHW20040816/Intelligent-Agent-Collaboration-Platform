"""BM25 混合检索单元测试。

覆盖：中文 bigram 分词器、BM25 打分、混合融合排序（词面命中提升 /
BM25-only 并集召回 / 分数保持 0..1）、纯向量回退、空库、语料缓存与
owner 隔离。动机与评测口径见 README 附录 A §5。
"""

from contextlib import nullcontext

import pytest

from app.config import settings
from app.core import rag

# ─── 分词器 ──────────────────────────────────────────────────────────


def test_tokenize_chinese_bigram_and_ascii_words():
    toks = rag._tokenize("审计哈希链 Audit_Log 防篡改")
    # CJK 连续段切 bigram
    assert "审计" in toks and "哈希" in toks and "希链" in toks
    assert "防篡" in toks and "篡改" in toks
    # ASCII 按词（含下划线），统一小写
    assert "audit_log" in toks
    assert "Audit" not in toks
    assert rag._tokenize("字") == ["字"]  # 单 CJK 字保留单字
    assert rag._tokenize("") == []
    assert rag._tokenize(None) == []  # type: ignore[arg-type]


def test_tokenize_mixed_runs():
    # CJK 段夹 ASCII：各段独立切分，不跨段组合
    toks = rag._tokenize("审计audit哈希")
    assert "审计" in toks and "哈希" in toks and "audit" in toks
    assert "计au" not in toks and "audit哈" not in toks


# ─── BM25 打分 ───────────────────────────────────────────────────────


def test_bm25_prefers_lexical_match():
    docs = ["登录限流 限制口令暴力猜解次数", "文件分片上传与断点续传"]
    idx = rag._BM25Index([rag._tokenize(d) for d in docs])
    scores = idx.scores(rag._tokenize("口令 暴力"))
    assert scores[0] > scores[1]
    assert idx.scores(rag._tokenize("完全无关词")) == [0.0, 0.0]


def test_bm25_empty_corpus():
    idx = rag._BM25Index([])
    assert idx.scores(["任意"]) == []


# ─── 融合与检索路径 ──────────────────────────────────────────────────


class _FakeVector:
    def tolist(self):
        return [0.1, 0.2]


class _FakeModel:
    def encode(self, texts, normalize_embeddings=False):
        # 所有文本同向量：向量路径同分，突出 BM25 词面通路的作用
        return _FakeVector()


def _make_collection(docs, metas, ids, query_slice=None):
    class _Coll:
        def count(self):
            return len(ids)

        def query(self, **kwargs):
            n = query_slice if query_slice is not None else kwargs["n_results"]
            return {
                "ids": [ids[:n]],
                "documents": [docs[:n]],
                "metadatas": [metas[:n]],
                "distances": [[0.5] * len(ids[:n])],
            }

        def get(self, **kwargs):
            return {"ids": ids, "documents": docs, "metadatas": metas}

    return _Coll()


@pytest.fixture()
def rag_env(monkeypatch):
    monkeypatch.setattr(rag, "_get_model", lambda: _FakeModel())
    monkeypatch.setattr(rag, "_cross_process_lock", lambda *a, **k: nullcontext())
    rag._bm25_cache.clear()
    yield
    rag._bm25_cache.clear()


_DOCS = ["登录限流 防止口令暴力猜解", "文件分片上传与断点续传"]
_METAS = [{"owner_id": "u1", "doc_id": "d0"}, {"owner_id": "u1", "doc_id": "d1"}]
_IDS = ["id0", "id1"]


@pytest.mark.asyncio
async def test_hybrid_promotes_lexical_match(rag_env, monkeypatch):
    monkeypatch.setattr(
        rag, "_get_collection", lambda: _make_collection(_DOCS, _METAS, _IDS)
    )
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)

    items = await rag.search_knowledge("口令 暴力", top_k=2, owner_id="u1")
    # 向量同分的前提下，词面命中的 d0 被提到第一位
    assert items[0]["metadata"]["doc_id"] == "d0"
    assert items[0]["bm25_score"] > 0
    assert items[0]["vector_score"] > 0
    # 融合分保持在 0..1（前端按"相似度"百分比展示）
    assert 0 < items[0]["score"] <= 1.0
    assert items[0]["score"] > items[1]["score"]


@pytest.mark.asyncio
async def test_hybrid_unions_bm25_only_hits(rag_env, monkeypatch):
    # 向量候选池被桩压到只返回第一条：BM25 命中的第二条仍应进结果
    coll = _make_collection(_DOCS, _METAS, _IDS, query_slice=1)
    monkeypatch.setattr(rag, "_get_collection", lambda: coll)
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)

    items = await rag.search_knowledge("断点续传", top_k=2, owner_id="u1")
    assert len(items) == 2
    bm25_only = next(i for i in items if i["metadata"]["doc_id"] == "d1")
    assert bm25_only["vector_score"] == 0.0
    assert bm25_only["bm25_score"] > 0
    assert "断点续传" in bm25_only["document"]  # document 从语料回填


@pytest.mark.asyncio
async def test_hybrid_disabled_pure_vector(rag_env, monkeypatch):
    monkeypatch.setattr(
        rag, "_get_collection", lambda: _make_collection(_DOCS, _METAS, _IDS)
    )
    monkeypatch.setattr(settings, "rag_hybrid_enabled", False)

    items = await rag.search_knowledge("口令 暴力", top_k=2)
    # 纯向量路径：分数即相似度 1/(1+distance)，无 BM25 附加键
    assert all(i["score"] == 1.0 / 1.5 for i in items)
    assert all("bm25_score" not in i for i in items)


@pytest.mark.asyncio
async def test_search_empty_collection(rag_env, monkeypatch):
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)
    monkeypatch.setattr(
        rag, "_get_collection", lambda: _make_collection([], [], [])
    )
    assert await rag.search_knowledge("口令") == []


@pytest.mark.asyncio
async def test_hybrid_owner_isolation(rag_env, monkeypatch):
    # 语料按 owner 过滤：BM25 通路同样不允许读到他人文档
    docs = ["口令暴力猜解防护", "他人私有产物"]
    metas = [{"owner_id": "u1", "doc_id": "mine"}, {"owner_id": "u2", "doc_id": "theirs"}]
    ids = ["i0", "i1"]

    captured = {}

    class _IsolationColl:
        def count(self):
            return len(ids)

        def query(self, **kwargs):
            captured["query_where"] = kwargs.get("where")
            # 模拟 Chroma 的 where 过滤行为（向量路径同样按 owner 过滤）
            where = kwargs.get("where")
            owner = where["owner_id"] if where else None
            keep = [
                i for i, m in enumerate(metas)
                if owner is None or m["owner_id"] == owner
            ]
            n = kwargs["n_results"]
            keep = keep[:n]
            return {
                "ids": [[ids[i] for i in keep]],
                "documents": [[docs[i] for i in keep]],
                "metadatas": [[metas[i] for i in keep]],
                "distances": [[0.5] * len(keep)],
            }

        def get(self, **kwargs):
            captured["get_where"] = kwargs.get("where")
            # 模拟 Chroma 的 where 过滤行为
            where = kwargs.get("where")
            owner = where["owner_id"] if where else None
            keep = [i for i, m in enumerate(metas) if owner is None or m["owner_id"] == owner]
            return {
                "ids": [ids[i] for i in keep],
                "documents": [docs[i] for i in keep],
                "metadatas": [metas[i] for i in keep],
            }

    monkeypatch.setattr(rag, "_get_collection", lambda: _IsolationColl())
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)

    items = await rag.search_knowledge("口令 暴力", top_k=5, owner_id="u1")
    assert captured["get_where"] == {"owner_id": "u1"}
    assert all(i["metadata"]["owner_id"] == "u1" for i in items)


@pytest.mark.asyncio
async def test_hybrid_admin_scope_uses_capped_corpus(rag_env, monkeypatch):
    # owner_id=None（管理员/内部调用）：语料走 limit=_BM25_MAX_CORPUS 分支
    calls = {"get_kwargs": []}
    docs = ["口令暴力猜解防护", "与查询无关的文档"]
    metas = [{"doc_id": "d0"}, {"doc_id": "d1"}]
    ids = ["i0", "i1"]

    class _AdminColl:
        def count(self):
            return len(ids)

        def query(self, **kwargs):
            n = kwargs["n_results"]
            return {
                "ids": [ids[:n]],
                "documents": [docs[:n]],
                "metadatas": [metas[:n]],
                "distances": [[0.5] * n],
            }

        def get(self, **kwargs):
            calls["get_kwargs"].append(kwargs)
            return {"ids": ids, "documents": docs, "metadatas": metas}

    monkeypatch.setattr(rag, "_get_collection", lambda: _AdminColl())
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)

    items = await rag.search_knowledge("口令 暴力", top_k=2)
    assert "where" not in calls["get_kwargs"][0]
    assert calls["get_kwargs"][0]["limit"] == rag._BM25_MAX_CORPUS
    assert items[0]["metadata"]["doc_id"] == "d0"


@pytest.mark.asyncio
async def test_hybrid_bm25_candidates_capped(rag_env, monkeypatch):
    # 语料 18 篇全部词面命中：只有前 _HYBRID_BM25_CANDIDATES(15) 篇参与融合
    n_docs = 18
    docs = [f"口令暴力猜解防护 文档{i}" for i in range(n_docs)]
    metas = [{"doc_id": f"d{i}"} for i in range(n_docs)]
    ids = [f"i{i}" for i in range(n_docs)]

    class _Coll:
        def count(self):
            return n_docs

        def query(self, **kwargs):
            n = kwargs["n_results"]
            return {
                "ids": [ids[:n]],
                "documents": [docs[:n]],
                "metadatas": [metas[:n]],
                "distances": [[2.0] * n],  # 向量路径全低分
            }

        def get(self, **kwargs):
            return {"ids": ids, "documents": docs, "metadatas": metas}

    monkeypatch.setattr(rag, "_get_collection", lambda: _Coll())
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)

    items = await rag.search_knowledge("口令 暴力", top_k=10)
    assert len(items) <= 10
    # 截断后仍有 BM25 命中进入结果，且分数区间合法
    assert all(0 < i["score"] <= 1 for i in items)
    assert any(i["bm25_score"] > 0 for i in items)


def test_bm25_cache_reuse_and_clear(rag_env, monkeypatch):
    monkeypatch.setattr(settings, "rag_hybrid_enabled", True)
    coll = _make_collection(_DOCS, _METAS, _IDS)
    monkeypatch.setattr(rag, "_get_collection", lambda: coll)

    # 直接压缓存：同 key 第二次调用应命中，不再触碰 collection.get
    calls = {"get": 0}
    orig_get = coll.get

    def counting_get(**kwargs):
        calls["get"] += 1
        return orig_get(**kwargs)

    coll.get = counting_get
    rag._get_bm25_state(coll, {"owner_id": "u1"})
    rag._get_bm25_state(coll, {"owner_id": "u1"})
    assert calls["get"] == 1

    # 超过容量上限后整表清空重建（换一个未缓存的过滤条件触发重建路径）
    for n in range(40):
        rag._bm25_cache[(str(n), "", 0)] = (0.0, [], [], [], rag._BM25Index([]))
    rag._get_bm25_state(coll, {"owner_id": "u2"})
    assert len(rag._bm25_cache) == 1
