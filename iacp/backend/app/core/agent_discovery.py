import os
import threading
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from app.core.embedding import get_embedding_model

_index = None  # faiss.IndexFlatIP | None
_agent_ids: list[str] = []
_id_to_agent: dict = {}
# 索引与 id 列表必须整体替换，否则重建期间的查询会拿到错位的映射
_index_lock = threading.Lock()


def _get_model():
    return get_embedding_model()


def _get_faiss():
    """惰性导入 faiss，未安装时抛出清晰的错误。"""
    try:
        import faiss
        import numpy as np
        return faiss, np
    except ImportError:
        raise RuntimeError(
            "faiss-cpu 未安装。安装方式: pip install faiss-cpu"
        )


def _build_agent_text(agent: dict) -> str:
    caps = agent.get("capabilities", [])
    text = f"{agent.get('name', '')} {agent.get('type', '')} "
    text += " ".join(
        f"{c.get('name', '')} {c.get('description', '')} {' '.join(c.get('tags', []))}"
        for c in caps
    )
    return text


def build_index(agents: list[dict]):
    global _index, _agent_ids, _id_to_agent

    if not agents:
        with _index_lock:
            _index = None
            _agent_ids = []
            _id_to_agent = {}
        return

    faiss, np = _get_faiss()
    model = _get_model()
    texts = [_build_agent_text(a) for a in agents]
    embeddings = model.encode(texts, normalize_embeddings=True)
    vectors = embeddings.astype(np.float32)

    dim = vectors.shape[1]
    new_index = faiss.IndexFlatIP(dim)
    new_index.add(vectors)
    new_ids = [agent["id"] for agent in agents]
    new_mapping = {agent["id"]: agent for agent in agents}

    # 一次性替换，保证查询侧看到的 index 与 id 列表始终一致
    with _index_lock:
        _index = new_index
        _agent_ids = new_ids
        _id_to_agent = new_mapping


def search_agents(query_text: str, top_k: int = 5) -> list[tuple[str, float]]:
    with _index_lock:
        index = _index
        agent_ids = list(_agent_ids)
    if index is None or not agent_ids:
        return []

    _, np = _get_faiss()
    model = _get_model()
    query_vec = model.encode([query_text], normalize_embeddings=True).astype(np.float32)

    scores, indices = index.search(query_vec, min(top_k, len(agent_ids)))
    results = []
    for i in range(len(indices[0])):
        idx = int(indices[0][i])
        if 0 <= idx < len(agent_ids):
            results.append((agent_ids[idx], float(scores[0][i])))
    return results
