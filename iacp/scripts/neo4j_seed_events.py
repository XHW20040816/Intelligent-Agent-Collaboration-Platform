"""演练数据注入：往 Outbox 写 ``ontology.changed``（仅测试用，不进生产路径）。

为什么需要它：这个 kind 集群里没有任何真实完成的子任务（Agent 端点不可达），
Outbox 是空的，于是"从事实源重建图"这件事没有素材可演。这里用**生产的写入
函数** `outbox.enqueue` 造事件——不是直接 INSERT，也不是直接写 Neo4j——随后
事件照样走 Relay → Kafka → neo4j-sync-worker 的正常链路进图。这样演练覆盖的
是"事件 → 图"和"事件 → 图重建"两条路，而不是绕过链路手搓节点。

    kubectl exec -i -n iacp deploy/iacp-api -- python - < scripts/neo4j_seed_events.py -- --count 12

输出 JSON：注入了多少条事件、涉及多少个 (concept_id, owner_id)。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from datetime import datetime, timezone


async def main(args) -> int:
    from app.db import async_session
    from app.pro import outbox

    owners = ["drill-owner-a", "drill-owner-b", "drill-owner-c"]
    now = datetime.now(timezone.utc).isoformat()
    pairs: set[tuple[str, str]] = set()
    async with async_session() as db:
        for i in range(args.count):
            concept_id = f"{args.prefix}:concept:{i}"
            owner = owners[i % len(owners)]
            pairs.add((concept_id, owner))
            outbox.enqueue(
                db,
                event_id=f"evt_{uuid.uuid4().hex}",
                event_type="ontology.changed",
                aggregate_id=f"{args.prefix}-task",
                partition_key=f"{args.prefix}-task",
                payload={
                    "concept_id": concept_id,
                    "name": f"演练概念 {i}",
                    "owner_id": owner,
                    "project_id": f"{args.prefix}:project:{i % 2}",
                    "article_id": f"{args.prefix}:article:{i}",
                    "occurred_at": now,
                },
            )
        await db.commit()
    print(
        json.dumps(
            {
                "enqueued": args.count,
                "distinct_pairs": len(pairs),
                "prefix": args.prefix,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="注入 ontology.changed 演练事件")
    parser.add_argument("--count", type=int, default=12)
    parser.add_argument("--prefix", default="drill")
    raise SystemExit(asyncio.run(main(parser.parse_args())))
