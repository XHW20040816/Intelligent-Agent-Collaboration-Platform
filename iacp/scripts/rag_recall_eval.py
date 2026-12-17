"""RAG 召回评测：标注集 × Recall@k / MRR / nDCG / 归属隔离 / 延迟。

回答的问题是：RAG 证据层（ChromaDB + sentence-transformers）在给定标注集上，
把"正确的依据"排到前面了吗？跨用户隔离真的挡住了吗？

与项目其它评测同一口径：

- 标注集为**构造式**（``iacp/experiments/rag-eval/dataset.json``，38 篇执行产物
  风格文档 + 40 条改述查询），不是线上真实语料的人工多标注；结论只代表
  "该嵌入模型 + 该检索实现在这套标注集上的召回表现"。
- 评测走**真实检索代码路径** ``app.core.rag.search_knowledge``（含 embedding、
  where 归属过滤、cosine 相似度），只在独立临时持久化目录建索引，
  **不触碰生产 chroma_db**；评测结束临时目录即删除。

指标：

- Recall@1 / @3 / @5：top-k 内是否命中至少一篇相关文档；
- MRR@10：第一篇相关文档排名倒数的均值；
- nDCG@5：多相关文档按梯度折算的排序质量；
- 隔离泄漏数：换用他人 owner_id 检索时，本应不可见的文档出现次数（期望 0）；
- 延迟：单查询（encode + search）p50 / p95。

用法（在 iacp/backend 的 venv 下）::

    python ../scripts/rag_recall_eval.py
    python ../scripts/rag_recall_eval.py --json-out ../experiments/results/rag-recall-eval.json
    python ../scripts/rag_recall_eval.py --min-recall-at-5 0.9   # 调高门禁

退出码：召回达标且泄漏为 0 → 0；否则 1。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DEFAULT_DATASET = Path(__file__).resolve().parents[1] / "experiments" / "rag-eval" / "dataset.json"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "experiments" / "results" / "rag-recall-eval.json"


def load_dataset(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    docs = data.get("documents") or []
    queries = data.get("queries") or []
    if not docs or not queries:
        raise ValueError(f"{path}: documents/queries 不能为空")
    doc_ids = {d["id"] for d in docs}
    for q in queries:
        bad = [r for r in q["relevant"] if r not in doc_ids]
        if bad:
            raise ValueError(f"{path}: 查询 {q['id']} 引用了不存在的文档 {bad}")
    return data


def format_document(doc: dict) -> str:
    """按 index_execution_result 的真实格式拼装可检索文本（证据层入库口径）。"""
    parts = [f"智能体类型: {doc['agent_type']}", f"任务: {doc['description']}"]
    files = doc.get("files") or {}
    for path_, content in files.items():
        parts.append(f"files/{path_}: {content}")
    for key, val in (doc.get("extra") or {}).items():
        parts.append(f"{key}: {val}")
    return "\n".join(parts)


def mrr_at_k(ranks: list[int], k: int = 10) -> float:
    vals = [1.0 / r for r in ranks if 0 < r <= k]
    return sum(vals) / len(ranks) if ranks else 0.0


def ndcg_at_k(hit_ranks_by_gain: list[tuple[int, float]], k: int = 5) -> float:
    """hit_ranks_by_gain: [(rank_1based, gain), ...] 仅含命中项。"""
    dcg = sum(g / math.log2(r + 1) for r, g in hit_ranks_by_gain if r <= k)
    ideal = sorted((g for _, g in hit_ranks_by_gain), reverse=True)
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal[:k]))
    return dcg / idcg if idcg > 0 else 0.0


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1)))))
    return ordered[idx]


async def evaluate(dataset: dict, top_k: int) -> dict:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    from app.core import rag  # 真实检索实现

    scratch = Path(tempfile.mkdtemp(prefix="rag_eval_"))
    results: dict = {"scratch_dir": str(scratch), "per_query": []}

    try:
        # 临时持久化目录 + 重建 collection 缓存：不触碰生产 chroma_db
        rag.PERSIST_DIR = str(scratch)
        rag._client = None
        rag._collection = None
        rag._cached_generation = None

        model = rag._get_model()
        docs = dataset["documents"]
        texts = [format_document(d) for d in docs]
        embeddings = model.encode(texts, normalize_embeddings=True).tolist()
        metadatas = [
            {
                "agent_type": d["agent_type"],
                "description": d["description"],
                "task_id": d["task_id"],
                "node_id": d.get("node_id", ""),
                "owner_id": d["owner_id"],
                "doc_id": d["id"],
                "indexed_at": datetime.now(timezone.utc).isoformat(),
            }
            for d in docs
        ]
        with rag._cross_process_lock():
            collection = rag._get_collection()
            collection.upsert(
                ids=[d["id"] for d in docs],
                embeddings=embeddings,
                documents=texts,
                metadatas=metadatas,
            )
        results["indexed_documents"] = len(docs)

        recalls = {1: [], 3: [], 5: []}
        first_ranks: list[int] = []
        ndcgs: list[float] = []
        latencies: list[float] = []
        leak_count = 0
        leak_samples: list[dict] = []
        isolation_violations = 0

        for q in dataset["queries"]:
            owner = q.get("owner_id")
            t0 = time.perf_counter()
            hits = await rag.search_knowledge(q["query"], top_k=top_k, owner_id=owner)
            latencies.append((time.perf_counter() - t0) * 1000.0)

            ranked_ids = [str((h.get("metadata") or {}).get("doc_id") or "") for h in hits]
            # 归属一致性：带 owner 过滤的检索不允许返回他人文档
            for h in hits:
                meta = h.get("metadata") or {}
                if owner and meta.get("owner_id") != owner:
                    isolation_violations += 1

            relevant = set(q["relevant"])
            ranks = [i + 1 for i, rid in enumerate(ranked_ids) if rid in relevant]
            for k in recalls:
                recalls[k].append(1.0 if any(r <= k for r in ranks) else 0.0)
            first_ranks.append(min(ranks) if ranks else 0)
            gains = [(r, 1.0) for r in ranks]
            ndcgs.append(ndcg_at_k(gains, 5))
            results["per_query"].append({
                "query_id": q["id"],
                "relevant": q["relevant"],
                "top": ranked_ids[:5],
                "first_relevant_rank": min(ranks) if ranks else None,
            })

        # 隔离探针：拿每个 owner 的一条查询，换他人身份检索，相关文档必须不可见
        owners = sorted({d["owner_id"] for d in docs})
        probe_queries = {}
        for q in dataset["queries"]:
            probe_queries.setdefault(q["owner_id"], q)
        for owner_a, q in probe_queries.items():
            for owner_b in owners:
                if owner_b == owner_a:
                    continue
                hits = await rag.search_knowledge(q["query"], top_k=top_k, owner_id=owner_b)
                for h in hits:
                    meta = h.get("metadata") or {}
                    if meta.get("doc_id") in set(q["relevant"]):
                        leak_count += 1
                        leak_samples.append({
                            "query": q["id"],
                            "viewer": owner_b,
                            "leaked_doc": meta.get("doc_id"),
                        })

        n = len(first_ranks)
        recall_at_5 = sum(recalls[5]) / n if n else 0.0
        results["metrics"] = {
            "queries": n,
            "recall_at_1": sum(recalls[1]) / n if n else 0.0,
            "recall_at_3": sum(recalls[3]) / n if n else 0.0,
            "recall_at_5": recall_at_5,
            "mrr_at_10": mrr_at_k(first_ranks, 10),
            "ndcg_at_5": sum(ndcgs) / len(ndcgs) if ndcgs else 0.0,
            "latency_ms_p50": percentile(latencies, 50),
            "latency_ms_p95": percentile(latencies, 95),
        }
        results["isolation"] = {
            "owner_filter_violations": isolation_violations,
            "cross_owner_leaks": leak_count,
            "leak_samples": leak_samples[:10],
        }
        return results
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="RAG 召回评测（离线，独立临时索引）")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--json-out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--min-recall-at-5", type=float, default=0.85, help="召回门禁")
    args = parser.parse_args()

    dataset = load_dataset(args.dataset)
    print(f"[rag-eval] dataset={args.dataset} docs={len(dataset['documents'])} queries={len(dataset['queries'])}")
    results = asyncio.run(evaluate(dataset, args.top_k))
    results["generated_at"] = datetime.now(timezone.utc).isoformat()
    results["dataset"] = str(args.dataset)
    results["threshold"] = {"min_recall_at_5": args.min_recall_at_5}

    m = results["metrics"]
    iso = results["isolation"]
    print(
        f"[rag-eval] Recall@1={m['recall_at_1']:.3f} @3={m['recall_at_3']:.3f} "
        f"@5={m['recall_at_5']:.3f} MRR@10={m['mrr_at_10']:.3f} "
        f"latency p50={m['latency_ms_p50']:.0f}ms p95={m['latency_ms_p95']:.0f}ms"
    )
    print(
        f"[rag-eval] isolation: owner_filter_violations={iso['owner_filter_violations']} "
        f"cross_owner_leaks={iso['cross_owner_leaks']}"
    )

    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[rag-eval] report -> {args.json_out}")

    passed = m["recall_at_5"] >= args.min_recall_at_5 and iso["cross_owner_leaks"] == 0
    print(f"[rag-eval] {'PASS' if passed else 'FAIL'} (recall@5 >= {args.min_recall_at_5}, leaks == 0)")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
