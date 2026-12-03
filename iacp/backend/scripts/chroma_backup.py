"""ChromaDB 证据向量备份 / 恢复。

用法：
    python scripts/chroma_backup.py backup  --out backups/chroma-20261202.json
    python scripts/chroma_backup.py restore --in  backups/chroma-20261202.json [--force]

备份为单文件 JSON（含 ids / documents / metadatas / embeddings 与校验和），
不直接打包运行中的 sqlite 目录，避免热拷贝导致索引不一致；恢复在独立进程中
按批 upsert，可跨机器迁移。脚本不自动删除已有向量，--force 才允许覆盖同 id。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chromadb  # noqa: E402

from app.core.rag import COLLECTION_NAME, PERSIST_DIR  # noqa: E402


def _client():
    return chromadb.PersistentClient(path=os.path.abspath(PERSIST_DIR))


def _jsonable(value):
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def backup(out_path: str) -> None:
    collection = _client().get_or_create_collection(COLLECTION_NAME)
    count = collection.count()
    payload = {"collection": COLLECTION_NAME, "count": count, "ids": [], "documents": [],
               "metadatas": [], "embeddings": []}
    batch = 500
    for offset in range(0, count, batch):
        chunk = collection.get(
            limit=batch, offset=offset,
            include=["documents", "metadatas", "embeddings"],
        )
        payload["ids"].extend(chunk["ids"])
        payload["documents"].extend(chunk["documents"])
        payload["metadatas"].extend(chunk["metadatas"])
        payload["embeddings"].extend(chunk["embeddings"])
    body = json.dumps(payload, ensure_ascii=False, default=_jsonable).encode("utf-8")
    payload["sha256"] = hashlib.sha256(body).hexdigest()
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, default=_jsonable), encoding="utf-8")
    print(f"backup ok: {count} vectors -> {out_path}")


def restore(in_path: str, force: bool = False) -> None:
    payload = json.loads(Path(in_path).read_text(encoding="utf-8"))
    core = {k: payload[k] for k in ("collection", "count", "ids", "documents", "metadatas", "embeddings")}
    digest = hashlib.sha256(json.dumps(core, ensure_ascii=False).encode("utf-8")).hexdigest()
    if payload.get("sha256") and payload["sha256"] != digest:
        raise SystemExit("备份文件校验失败，拒绝恢复")
    collection = _client().get_or_create_collection(COLLECTION_NAME)
    if collection.count() and not force:
        raise SystemExit(f"目标集合已有 {collection.count()} 条，加 --force 才会覆盖同 id")
    batch = 500
    for offset in range(0, len(payload["ids"]), batch):
        sl = slice(offset, offset + batch)
        collection.upsert(
            ids=payload["ids"][sl],
            documents=payload["documents"][sl],
            metadatas=payload["metadatas"][sl],
            embeddings=payload["embeddings"][sl],
        )
    print(f"restore ok: {collection.count()} vectors")


def verify(in_path: str) -> None:
    """校验备份文件完整性：结构、校验和与 embedding 维度一致性（不写库）。"""
    payload = json.loads(Path(in_path).read_text(encoding="utf-8"))
    for key in ("collection", "count", "ids", "documents", "metadatas", "embeddings", "sha256"):
        if key not in payload:
            raise SystemExit(f"备份文件缺少字段: {key}")
    core = {k: payload[k] for k in ("collection", "count", "ids", "documents", "metadatas", "embeddings")}
    digest = hashlib.sha256(json.dumps(core, ensure_ascii=False).encode("utf-8")).hexdigest()
    if payload["sha256"] != digest:
        raise SystemExit("校验失败：sha256 与内容不符（文件可能被篡改或截断）")
    n = len(payload["ids"])
    if n != payload["count"]:
        raise SystemExit(f"校验失败：ids 数量 {n} 与声明 count {payload['count']} 不符")
    for field in ("documents", "metadatas", "embeddings"):
        if len(payload[field]) != n:
            raise SystemExit(f"校验失败：{field} 数量与 ids 不一致")
    dims = {len(e) for e in payload["embeddings"] if e is not None}
    if len(dims) > 1:
        raise SystemExit(f"校验失败：embedding 维度不一致 {sorted(dims)}")
    print(f"verify ok: {n} vectors, embedding dim={next(iter(dims), '?')}, sha256 match")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--out", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--in", dest="inp", required=True)
    r.add_argument("--force", action="store_true")
    v = sub.add_parser("verify", help="校验备份文件完整性（不写库）")
    v.add_argument("--in", dest="inp", required=True)
    args = parser.parse_args()
    if args.cmd == "backup":
        backup(args.out)
    elif args.cmd == "restore":
        restore(args.inp, args.force)
    else:
        verify(args.inp)
