"""从 PostgreSQL 重建 Neo4j 图投影（社区版单副本的可用性答案）。

Neo4j 社区版没有因果集群/多副本，这是产品限制，改 `replicas: 2` 只会起
两个互相不知道对方存在的库。但这份图不是事实源，是**派生索引**：

    子任务完成 → Outbox 写入 ontology.changed（与业务状态同事务提交）
               → Relay 发 Kafka → neo4j-sync-worker → 幂等 MERGE 进图

所以正确性问题不是"有没有副本可切"，而是两件更硬的事：
  1. 图丢了能不能从事实源零歧义重建；
  2. 重建出来的图与事实是否一致（而不是"看起来有数据"）。

运行期已内置自动对账（启动补一次 + 按周期补缺失），本脚本是离线/现场
复核入口，输出 JSON 证据：

  - 只补缺失、不清图；重放走**同一个** `sync_ontology_event`，不另写
    Cypher——重建路径与运行路径一旦分叉，重建就等于造假；
  - `--wipe` 先按 Ontology/文章主数据全量重建知识图（丢盘场景），再补
    运行期 `agent:*` 概念与 Task/SubTask 执行图；
  - 重建后核对缺失集合为空；
  - 同一批事实再重放一遍，断言点/边计数不变（幂等）。

用法（在 api Pod 内执行，需要 DB 与 Neo4j 都可达）：

    kubectl exec -i -n iacp deploy/iacp-api -- python - < scripts/neo4j_rebuild.py
    kubectl exec -i -n iacp deploy/iacp-api -- python - < scripts/neo4j_rebuild.py -- --wipe

输出 JSON 为证据，`ok=true` 表示重建完整且幂等。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import datetime, timezone


async def main(args) -> int:
    from app.config import settings
    from app.db import async_session
    from app.pro.extensions import (
        rebuild_graph_projection,
        sync_ontology_event,
        sync_task_event,
    )
    from app.services import graph_projection

    started = time.time()
    evidence: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "neo4j_uri": settings.neo4j_uri,
        "source": args.source,
        "wipe": bool(args.wipe),
        "ontology": None,
        "ok": False,
    }

    if not settings.neo4j_enabled:
        evidence["error"] = "NEO4J_ENABLED=false，重建无从谈起"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 2

    # 丢盘场景：先从 Ontology/文章主数据把知识图整体重建，再补运行期投影
    if args.wipe:
        evidence["ontology"] = await rebuild_graph_projection()

    async with async_session() as db:
        result = await graph_projection.rebuild(
            db,
            verify=True,
            trigger="script",
            source=args.source,
            sync_concept=sync_ontology_event,
            sync_task=sync_task_event,
        )

    evidence.update(result)
    evidence["elapsed_s"] = round(time.time() - started, 1)
    evidence["ok"] = bool(
        result.get("ok")
        and result.get("missing", {}).get("total", 1) == 0
        and result.get("idempotent") is not False
        and (not args.wipe or (evidence["ontology"] or {}).get("enabled"))
    )
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从 Postgres 重建 Neo4j 图投影")
    parser.add_argument("--wipe", action="store_true", help="丢盘场景：先按主数据全量重建知识图")
    parser.add_argument(
        "--source",
        choices=["auto", "events", "subtasks"],
        default="auto",
        help="auto=事件优先、业务表补齐；events/subtasks 可强制单一来源",
    )
    parsed = parser.parse_args()
    code = asyncio.run(main(parsed))
    raise SystemExit(code)
