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
    except ImportError as _exc:
        raise RuntimeError(
            "faiss-cpu 未安装。安装方式: pip install faiss-cpu"
        ) from _exc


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


def search_agents(
    query_text: str,
    top_k: int = 5,
    valid_ids: set[str] | None = None,
) -> list[tuple[str, float]]:
    """语义检索 Agent。

    valid_ids: 调用方传入的当前有效候选 id 集合。多 worker 下某个 worker 的
    索引可能陈旧（其它 worker 注册/下线了 Agent），若本机索引与有效候选明显
    脱节（有效候选大半不在索引里），返回空让调用方降级为类型匹配，避免选出
    已下线或不存在的 Agent。
    """
    with _index_lock:
        index = _index
        agent_ids = list(_agent_ids)
    if index is None or not agent_ids:
        return []

    if valid_ids:
        present = len(valid_ids & set(agent_ids))
        # 超过一半的有效候选不在本机索引里 → 判定索引陈旧，弃用
        if present < len(valid_ids) / 2:
            return []

    _, np = _get_faiss()
    model = _get_model()
    query_vec = model.encode([query_text], normalize_embeddings=True).astype(np.float32)

    # 索引是全量 Agent，同类型候选可能只占少数；只搜 top_k 会被其它类型的高分
    # 挤占，导致有效候选被漏掉。Agent 总量小（几十级），直接全量搜索再过滤。
    k = len(agent_ids)
    scores, indices = index.search(query_vec, k)
    results = []
    for i in range(len(indices[0])):
        idx = int(indices[0][i])
        if not (0 <= idx < len(agent_ids)):
            continue
        agent_id = agent_ids[idx]
        # 调用方给了有效候选集时，只返回集合内的结果——
        # 否则跨类型/已下线的 Agent 会混进排序，稀释有效候选的分数
        if valid_ids and agent_id not in valid_ids:
            continue
        results.append((agent_id, float(scores[0][i])))
        if len(results) >= top_k:
            break
    return results
