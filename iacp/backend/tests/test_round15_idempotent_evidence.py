"""第十五轮：证据层按 `task_id + 节点` 做幂等写入。

问题：`index_execution_result` 每次都用 `uuid4()` 当文档 ID，同一个任务的同一个
节点重跑一次（自愈重试、进程崩溃后重新执行、将来加的执行重跑）就在知识库里多一条
内容重复的证据。证据重复会同时污染两处：

- RAG 检索：同一个节点占掉 top_k 的多个名额，检索结果多样性下降；
- LLMWiki 整理：重复证据被当成"不同证据"喂给模型，整理出的条目也重复。

修复：文档 ID 由 `evidence_doc_id(task_id, description, node_id)` 确定性算出，
写入改用 `upsert` —— 同 ID 覆盖、新 ID 插入。
"""
import inspect
import sys
import uuid
from contextlib import nullcontext

import chromadb
import numpy as np
import pytest

sys.path.insert(0, ".")

from app.core import rag  # noqa: E402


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
    client = chromadb.EphemeralClient()
    name = f"test_idem_{uuid.uuid4().hex[:8]}"
    collection = client.create_collection(
        name=name,
        metadata={"hnsw:space": "cosine"},
    )
    monkeypatch.setattr(rag, "_get_collection", lambda: collection)
    monkeypatch.setattr(rag, "_get_model", lambda: _FakeModel())
    monkeypatch.setattr(rag, "_cross_process_lock", lambda *a, **k: nullcontext())
    yield collection
    try:
        client.delete_collection(name)
    except Exception:
        pass


# ─── 文档 ID 的确定性 ────────────────────────────────────────────────


def test_doc_id_is_deterministic_per_task_and_node():
    a = rag.evidence_doc_id("task-1", "实现登录接口", "node_1")
    b = rag.evidence_doc_id("task-1", "实现登录接口", "node_1")
    assert a == b
    # 必须是合法且可复现的字符串 ID，不能是随机 uuid
    assert a.startswith(rag.EVIDENCE_ID_PREFIX)
    assert len(a) == len(rag.EVIDENCE_ID_PREFIX) + 40  # sha1 hexdigest


def test_doc_id_differs_by_task_node_and_description():
    base = rag.evidence_doc_id("task-1", "实现登录接口", "node_1")
    assert base != rag.evidence_doc_id("task-2", "实现登录接口", "node_1")
    assert base != rag.evidence_doc_id("task-1", "实现登录接口", "node_2")
    assert base != rag.evidence_doc_id("task-1", "实现注册接口", "node_1")


def test_doc_id_without_task_falls_back_to_random():
    """没有任务上下文时无法定义幂等范围，退回随机 ID（不能把所有证据挤成一条）。"""
    a = rag.evidence_doc_id("", "实现登录接口", "node_1")
    b = rag.evidence_doc_id("", "实现登录接口", "node_1")
    assert a != b
    assert not a.startswith(rag.EVIDENCE_ID_PREFIX)


def test_index_uses_upsert_not_add():
    """回归守卫：写库必须用 upsert，用 add 遇到同 ID 会抛 DuplicateIDError。"""
    src = inspect.getsource(rag.index_execution_result)
    assert "collection.upsert(" in src
    assert "collection.add(" not in src


# ─── 真实 Chroma 集合上的幂等行为 ────────────────────────────────────


@pytest.mark.asyncio
async def test_rerun_same_node_overwrites_instead_of_duplicating(ephemeral_rag):
    common = dict(
        agent_type="code_agent",
        description="实现登录接口",
        task_id="task-1",
        owner_id="userA",
        node_id="node_1",
    )

    first_id = await rag.index_execution_result(
        output={"code": "def login(): return 'v1'"}, **common
    )
    second_id = await rag.index_execution_result(
        output={"code": "def login(): return 'v2'"}, **common
    )

    assert first_id == second_id, "同任务同节点重跑必须算出同一个文档 ID"
    docs = rag.list_documents(0, 50, owner_id="userA")
    assert docs["total"] == 1, "重跑不能在证据层新增重复条目"
    doc = docs["items"][0]
    assert doc["id"] == first_id
    # 内容以最后一次执行结果为准
    assert "v2" in doc["document"]
    assert "v1" not in doc["document"]
    assert doc["metadata"]["task_id"] == "task-1"
    assert doc["metadata"]["node_id"] == "node_1"


@pytest.mark.asyncio
async def test_same_description_different_nodes_are_kept_separately(ephemeral_rag):
    """LLM 规划出的 DAG 里可能出现描述相同的两个节点，不能互相覆盖。"""
    for node_id in ("node_1", "node_2"):
        await rag.index_execution_result(
            agent_type="test_agent",
            description="编写单元测试",
            output={"tests": f"# tests for {node_id}"},
            task_id="task-1",
            owner_id="userA",
            node_id=node_id,
        )

    docs = rag.list_documents(0, 50, owner_id="userA")
    assert docs["total"] == 2
    node_ids = {d["metadata"]["node_id"] for d in docs["items"]}
    assert node_ids == {"node_1", "node_2"}


@pytest.mark.asyncio
async def test_different_tasks_keep_their_own_evidence(ephemeral_rag):
    for task_id in ("task-1", "task-2"):
        await rag.index_execution_result(
            agent_type="code_agent",
            description="实现登录接口",
            output={"code": "print('hi')"},
            task_id=task_id,
            owner_id="userA",
            node_id="node_1",
        )

    assert rag.list_documents(0, 50, owner_id="userA")["total"] == 2


@pytest.mark.asyncio
async def test_upsert_keeps_ownership_metadata(ephemeral_rag):
    """覆盖写必须把 metadata 一起重写，否则重跑后证据会丢掉 owner_id 变成孤儿。"""
    await rag.index_execution_result(
        agent_type="code_agent",
        description="A 的产物",
        output={"code": "v1"},
        task_id="task-1",
        owner_id="userA",
        node_id="node_1",
    )
    await rag.index_execution_result(
        agent_type="code_agent",
        description="A 的产物",
        output={"code": "v2"},
        task_id="task-1",
        owner_id="userA",
        node_id="node_1",
    )

    docs = rag.list_documents(0, 50, owner_id="userA")
    assert docs["total"] == 1
    assert docs["items"][0]["metadata"]["owner_id"] == "userA"
    # 归属隔离仍然生效
    assert rag.list_documents(0, 50, owner_id="userB")["total"] == 0
