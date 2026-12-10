"""
RAG 证据层 — 基于 ChromaDB + sentence-transformers。

职责: 找依据。索引子任务执行产物 (代码/测试/文档/审查报告)，
并提供语义检索接口，为上层 LLMWiki / Ontology 提供原始证据。
知识整理由 llm_wiki.py 负责，业务对齐由 ontology.py 负责。
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager

import chromadb
from chromadb.config import Settings
from sentence_transformers import SentenceTransformer

from app.core.embedding import get_embedding_model

# ─── 模型与客户端 (懒加载单例) ────────────────────────────────────────

_client: "chromadb.PersistentClient | None" = None
_collection: "chromadb.Collection | None" = None
_init_lock = threading.RLock()
_cached_generation: str | None = None

COLLECTION_NAME = "iacp_knowledge"
PERSIST_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "chroma_db")
_LOCK_DIR = os.path.join(PERSIST_DIR, ".locks")
_GENERATION_FILE = os.path.join(PERSIST_DIR, ".generation")

# 统计读缓存：/knowledge/stats 会被前端轮询，且 count 走 SQLite。
# 原先每次调用都抢跨进程写锁（50ms 轮询），并发时 p95 出现 ~200ms 长尾；
# 统计是只读的、允许秒级延迟，这里按 (collection, owner) 做短 TTL 缓存，
# 并让统计不再参与写锁竞争（写锁仍由 add/delete 持有）。
_STATS_CACHE_TTL = 2.0
_stats_cache: dict[tuple[str, str | None], tuple[float, int]] = {}
_stats_cache_lock = threading.Lock()


class ChromaLockTimeout(TimeoutError):
    """多 worker 场景下跨进程 ChromaDB 锁等待超时。"""


# ─── 入库前脱敏 ──────────────────────────────────────────────────────
# 证据层会落盘任务产物（代码、配置、.env 等）。这些内容可能包含用户项目里
# 的数据库密码、第三方 API Key，一旦入库就会在语义检索/整理结果中复现。
# 因此在写入前按"敏感键名 = 值"和"已知令牌前缀"两类规则做脱敏，
# 降低凭据被写入知识库的风险（归属隔离是另一道防线）。
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_.\-]*(?:PASSWORD|PASSWD|PWD|SECRET|TOKEN|API[_-]?KEY|"
    r"PRIVATE[_-]?KEY|ACCESS[_-]?KEY|CREDENTIAL|AUTH)[A-Z0-9_.\-]*)"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|AKIA[0-9A-Z]{12,}|Bearer\s+[A-Za-z0-9._\-]{20,})"
)


def redact_secrets(text: str) -> str:
    """把文本中的凭据值替换为 ***REDACTED***（保留键名，便于检索语义）。"""
    if not text:
        return text
    # 先处理带前缀的令牌（Bearer/sk-/ghp_ 等），否则 `Authorization: Bearer xxx`
    # 会先被"键=值"规则吃掉 Bearer 关键字，把真正的 token 留在明文里。
    text = _SECRET_TOKEN_RE.sub("***REDACTED***", text)
    text = _SECRET_ASSIGN_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}***REDACTED***", text
    )
    return text


def _build_where(agent_type_filter: str | None, owner_id: str | None) -> dict | None:
    """组合 Chroma 的 where 条件；owner_id 为空表示不限制（管理员视图）。"""
    clauses = []
    if agent_type_filter:
        clauses.append({"agent_type": agent_type_filter})
    if owner_id is not None:
        clauses.append({"owner_id": owner_id})
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


@contextmanager
def _cross_process_lock(timeout: float = 60.0, stale: float = 120.0):
    """跨进程文件锁 — ChromaDB PersistentClient 底层是 SQLite，
    多个 worker 各有独立 client 指向同一目录，并发 add/delete 会锁库甚至损坏索引。
    用 O_CREAT|O_EXCL 建锁文件串行化所有读写；带陈旧锁清理防止进程崩溃后死锁。
    """
    os.makedirs(_LOCK_DIR, exist_ok=True)
    lock_path = os.path.join(_LOCK_DIR, "chroma.lock")
    deadline = time.time() + timeout
    acquired = False
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(lock_path)
            except OSError:
                age = 0.0
            if age > stale:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                raise ChromaLockTimeout(
                    f"等待 ChromaDB 跨进程锁超时 ({timeout}s)，可能有进程持有锁过久"
                )
            time.sleep(0.05)
    try:
        yield
    finally:
        if acquired:
            try:
                os.remove(lock_path)
            except OSError:
                pass


def _read_generation() -> str:
    try:
        with open(_GENERATION_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip() or "0"
    except OSError:
        return "0"


def _bump_generation() -> None:
    """清库后递增版本号，使其它 worker 的 collection 缓存失效并重建。"""
    current = _read_generation()
    nxt = str(int(current) + 1) if current.isdigit() else "1"
    tmp = _GENERATION_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(nxt)
    os.replace(tmp, _GENERATION_FILE)


def _get_model() -> SentenceTransformer:
    return get_embedding_model()


def _get_collection(verify_generation: bool = True) -> chromadb.Collection:
    global _client, _collection, _cached_generation
    # 进程内多线程并发进入时串行；跨进程由调用方的 _cross_process_lock 保证
    with _init_lock:
        generation = _read_generation() if verify_generation else _cached_generation
        stale_cache = (
            _client is None
            or _collection is None
            or (verify_generation and generation != _cached_generation)
        )
        if stale_cache:
            os.makedirs(PERSIST_DIR, exist_ok=True)
            _client = chromadb.PersistentClient(
                path=PERSIST_DIR,
                settings=Settings(anonymized_telemetry=False),
            )
            _collection = _client.get_or_create_collection(
                name=COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
            _cached_generation = generation
        return _collection


# ─── 索引 ────────────────────────────────────────────────────────────

EVIDENCE_ID_PREFIX = "ev_"


def evidence_doc_id(task_id: str, description: str, node_id: str = "") -> str:
    """证据文档的确定性 ID —— 幂等写入的键。

    键由 `task_id + 节点（node_id + 描述）` 决定：
    - 同一任务的同一个节点重跑（自愈重试、崩溃后重启、将来加的执行重跑）会算出
      同一个 ID，`upsert` 覆盖旧文档而不是新增一条内容重复的证据；
    - 带上 node_id 是因为 LLM 规划出的 DAG 里可能出现描述完全相同的两个节点
      （例如两个"编写单元测试"），只用描述会把它们互相覆盖、丢掉一条证据；
    - 不含 agent_type / 输出内容：这两者重跑前后会变，作为键会导致幂等失效。

    没有 task_id（如接口手工触发入库）时无法定义幂等范围，退回随机 ID。
    """
    task_id = (task_id or "").strip()
    if not task_id:
        return str(uuid.uuid4())
    key = "\x00".join(
        [task_id, (node_id or "").strip(), (description or "").strip()]
    )
    # sha1 只用于生成稳定的证据 ID（幂等去重键），不承担安全语义
    return EVIDENCE_ID_PREFIX + hashlib.sha1(
        key.encode("utf-8"), usedforsecurity=False
    ).hexdigest()


async def index_execution_result(
    agent_type: str,
    description: str,
    output: dict,
    task_id: str = "",
    owner_id: str = "",
    node_id: str = "",
) -> str:
    """将子任务执行产物写入知识库（异步安全，encode 在线程池执行）。

    owner_id 会写入 metadata，检索时据此做归属隔离：普通用户只能看到自己
    任务的证据，避免跨用户读取他人的生成代码与凭据。

    写入是幂等的：文档 ID 由 `evidence_doc_id(task_id, description, node_id)`
    算出，用 upsert 覆盖同 ID 的旧文档，重跑同一节点不会在证据层留下重复条目。
    """

    # 构建可检索的文本内容（入库前脱敏，避免把密钥写进知识库）
    text_parts = [
        f"智能体类型: {agent_type}",
        f"任务: {redact_secrets(description or '')}",
    ]
    for key, val in output.items():
        if key.startswith("_"):
            continue
        if isinstance(val, str):
            truncated = val[:3000] if len(val) > 3000 else val
            text_parts.append(f"{key}: {redact_secrets(truncated)}")
        elif isinstance(val, dict):
            for path, content in val.items():
                if path.startswith("_") or not isinstance(content, str):
                    continue
                truncated = content[:3000] if len(content) > 3000 else content
                text_parts.append(f"{key}/{path}: {redact_secrets(truncated)}")
    document = "\n".join(text_parts)

    # 在线程池中执行 CPU 密集的 embedding 编码（锁外），只在写库时加跨进程锁
    def _encode_and_index():
        model = _get_model()
        embedding = model.encode([document], normalize_embeddings=True).tolist()
        doc_id = evidence_doc_id(task_id, description, node_id)
        with _cross_process_lock():
            collection = _get_collection()
            # upsert 而不是 add：同 ID 已存在时覆盖（幂等），不存在时插入
            collection.upsert(
                ids=[doc_id],
                embeddings=embedding,
                documents=[document],
                metadatas=[{
                    "agent_type": agent_type,
                    "description": redact_secrets((description or "")[:500]),
                    "task_id": task_id,
                    "node_id": node_id or "",
                    "owner_id": owner_id or "",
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
    owner_id: str | None = None,
) -> list[dict]:
    """语义检索知识库（异步安全）。

    owner_id 不为 None 时只检索该用户自己的证据（归属隔离）。
    """

    def _do_search():
        model = _get_model()
        query_embedding = model.encode([query], normalize_embeddings=True).tolist()  # 锁外编码
        with _cross_process_lock():
            collection = _get_collection()
            total = collection.count()
            if total == 0:
                return []
            where_filter = _build_where(agent_type_filter, owner_id)
            results = collection.query(
                query_embeddings=query_embedding,
                n_results=min(top_k, total),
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

    return await asyncio.to_thread(_do_search)


async def retrieve_evidence(
    query: str,
    top_k: int = 5,
    agent_type_filter: str | None = None,
    owner_id: str | None = None,
) -> list[dict]:
    """证据检索（找依据）— `search_knowledge` 的语义别名。"""
    return await search_knowledge(
        query, top_k=top_k, agent_type_filter=agent_type_filter, owner_id=owner_id
    )


def get_recent_evidence(limit: int = 20, owner_id: str | None = None) -> list[dict]:
    """返回最近入库的 N 条证据（含 id/document/metadata），供 LLMWiki 拉取待整理证据。

    owner_id 不为 None 时只返回该用户的证据。
    """
    where_filter = _build_where(None, owner_id)
    with _cross_process_lock():
        collection = _get_collection()
        total = collection.count()
        if total == 0:
            return []

        if where_filter is None:
            result = collection.get(
                limit=min(limit, total),
                include=["documents", "metadatas"],
            )
        else:
            # 先按归属过滤，再在进程内排序取前 limit 条
            result = collection.get(
                where=where_filter,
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

def get_knowledge_stats(owner_id: str | None = None) -> dict:
    """获取知识库统计信息；owner_id 不为 None 时只统计该用户的证据。

    统计是只读操作，不参与跨进程写锁；结果按 (collection, owner) 缓存
    `_STATS_CACHE_TTL` 秒，避免前端轮询把 SQLite count 放大成锁竞争长尾。
    """
    collection = _get_collection()
    key = (collection.name, owner_id)
    now = time.monotonic()
    with _stats_cache_lock:
        hit = _stats_cache.get(key)
        count = hit[1] if hit and now - hit[0] < _STATS_CACHE_TTL else None
    if count is None:
        if owner_id is None:
            count = collection.count()
        else:
            count = len(collection.get(where=_build_where(None, owner_id))["ids"])
        with _stats_cache_lock:
            _stats_cache[key] = (time.monotonic(), count)
    return {
        "total_documents": count,
        "collection_name": COLLECTION_NAME,
        # 不返回绝对路径：普通登录用户不需要知道 NAS/容器挂载拓扑。
        "persist_dir": "chroma_db",
    }


def clear_knowledge_base() -> int:
    """清空知识库，返回删除的文档数。"""
    global _client, _collection, _cached_generation
    with _stats_cache_lock:
        _stats_cache.clear()
    with _cross_process_lock():
        count = _get_collection().count()
        if _client is not None:
            _client.delete_collection(COLLECTION_NAME)
        _collection = None
        _cached_generation = None
        # 递增版本号，让其它 worker 下次访问时重建自己的 client/collection 缓存
        _bump_generation()
        return count


def list_documents(offset: int = 0, limit: int = 50, owner_id: str | None = None) -> dict:
    """分页列出知识库中的文档；owner_id 不为 None 时只列该用户的证据。

    Args:
        offset: 偏移量
        limit: 每页数量
        owner_id: 归属过滤（None = 全部，仅管理员/内部调用使用）

    Returns:
        {"total": int, "items": [{"id": str, "document": str, "metadata": dict}, ...]}
    """
    where_filter = _build_where(None, owner_id)
    with _cross_process_lock():
        collection = _get_collection()

        if where_filter is None:
            total = collection.count()
            if total == 0:
                return {"total": 0, "items": []}
            end = min(offset + limit, total)
            ids = collection.get(ids=None, limit=end)["ids"]  # type: ignore[assignment]
            if not ids or len(ids) <= offset:
                return {"total": total, "items": []}
            page_ids = ids[offset:end]
            result = collection.get(
                ids=page_ids,
                include=["documents", "metadatas"],
            )
        else:
            all_ids = collection.get(where=where_filter)["ids"]  # type: ignore[assignment]
            total = len(all_ids)
            page_ids = all_ids[offset:offset + limit]
            if not page_ids:
                return {"total": total, "items": []}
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
