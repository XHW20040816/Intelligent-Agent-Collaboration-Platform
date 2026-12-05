"""从 PostgreSQL 重建 Neo4j 图投影（社区版单副本的可用性答案）。

Neo4j 社区版没有因果集群/多副本，这是产品限制，改 `replicas: 2` 只会起两个
互相不知道对方存在的库。但这份图不是事实源，是**派生索引**：

    子任务完成 → Outbox 写入 ontology.changed（与业务状态同事务提交）
               → Relay 发 Kafka → neo4j-sync-worker → 幂等 MERGE 进图

所以正确性问题不是"有没有副本可切"，而是两件更硬的事：
  1. 图丢了能不能从事实源零歧义重建；
  2. 重建出来的图与事实是否一致（而不是"看起来有数据"）。

本脚本把这两件事变成可执行的读数：
  - 读 `outbox_events` 里全部 `ontology.changed` 事件（与 Worker 消费的是
    同一批 payload），按时间升序逐条走**同一个** `sync_ontology_event`，
    不另写一套 Cypher——重建路径与运行路径一旦分叉，重建就等于造假；
  - `--wipe` 先清空图，模拟"丢盘"；
  - 重建后核对：事件里出现过的 (concept_id, owner_id) 是否全部在图中；
  - 再重放一遍，断言点/边计数不变（幂等）。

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


async def _scalar(session, cypher: str) -> int:
    result = await session.run(cypher)
    row = await result.single()
    return int(row[0]) if row is not None else 0


async def _graph_counts(driver) -> dict:
    async with driver.session() as session:
        nodes = await _scalar(session, "MATCH (n) RETURN count(n)")
        concepts = await _scalar(session, "MATCH (c:Concept) RETURN count(c)")
        rels = await _scalar(session, "MATCH ()-[r]->() RETURN count(r)")
        result = await session.run(
            "MATCH (c:Concept) RETURN c.concept_id AS concept_id, c.owner_id AS owner_id"
        )
        pairs = {(r["concept_id"], r["owner_id"]) async for r in result}
    return {
        "nodes": nodes,
        "concepts": concepts,
        "relationships": rels,
        "pairs": pairs,
    }


async def _wipe(driver) -> int:
    async with driver.session() as session:
        return await _scalar(session, "MATCH (n) DETACH DELETE n RETURN count(*)")


async def _payloads_from_events(db) -> list[dict]:
    """事件源：Worker 当初消费的原始 payload（最精确）。"""
    from sqlalchemy import select

    from app.models.pro import OutboxEvent

    rows = (
        await db.execute(
            select(OutboxEvent.payload)
            .where(OutboxEvent.event_type == "ontology.changed")
            .order_by(OutboxEvent.created_at.asc())
        )
    ).scalars().all()
    return [dict(p) for p in rows if isinstance(p, dict) and p.get("concept_id")]


async def _payloads_from_subtasks(db) -> list[dict]:
    """业务源：从已完成子任务反推（Outbox 被清理后的兜底路径）。

    概念键必须与 ``_enqueue_node_knowledge_events`` 完全一致
    （``agent:{agent_type}`` + ``owner_id``）。两边一旦分叉，重建出来的图
    与运行期写入的就不是同一批节点——查得到，但查不准。
    """
    from sqlalchemy import select

    from app.models.task import SubTask, Task
    from app.pro.graph import _node_agent_type

    rows = (
        await db.execute(
            select(SubTask, Task)
            .join(Task, SubTask.task_id == Task.id)
            .where(SubTask.status == "completed")
            .order_by(SubTask.completed_at.asc())
        )
    ).all()
    payloads: list[dict] = []
    for subtask, task in rows:
        agent_type = _node_agent_type(subtask)
        if not agent_type:
            continue
        payloads.append(
            {
                "concept_id": f"agent:{agent_type}",
                "name": agent_type,
                "owner_id": task.owner_id or "",
                "task_id": task.id,
                "node_id": str(subtask.node_id or ""),
                "occurred_at": (
                    subtask.completed_at.isoformat() + "Z"
                    if subtask.completed_at
                    else None
                ),
            }
        )
    return payloads


async def main(args) -> int:
    from app.config import settings
    from app.db import async_session
    from app.pro.extensions import _get_driver, neo4j_available, sync_ontology_event

    started = time.time()
    evidence: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "neo4j_uri": settings.neo4j_uri,
        "source": args.source,
        "from_events": 0,
        "from_subtasks": 0,
        "wiped_nodes": None,
        "events": 0,
        "distinct_concepts": 0,
        "written_ok": 0,
        "errors": 0,
        "first_pass": None,
        "second_pass": None,
        "idempotent": None,
        "missing_in_graph": [],
        "ok": False,
    }

    if not settings.neo4j_enabled or not neo4j_available():
        evidence["error"] = "NEO4J_ENABLED=false 或 driver 缺失，重建无从谈起"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 2

    async with async_session() as db:
        from_events = await _payloads_from_events(db) if args.source in ("auto", "events") else []
        # auto：事件源优先，子任务源补齐事件里没有的概念（Outbox 被清理时）
        from_subtasks = (
            await _payloads_from_subtasks(db) if args.source in ("auto", "subtasks") else []
        )
    payloads = list(from_events)
    seen = {(str(p["concept_id"]), p.get("owner_id")) for p in payloads}
    for payload in from_subtasks:
        key = (str(payload["concept_id"]), payload.get("owner_id"))
        if key not in seen:
            seen.add(key)
            payloads.append(payload)
    evidence["from_events"] = len(from_events)
    evidence["from_subtasks"] = len(payloads) - len(from_events)
    expected = {(str(p["concept_id"]), p.get("owner_id")) for p in payloads}
    evidence["events"] = len(payloads)
    evidence["distinct_concepts"] = len(expected)

    driver = _get_driver()
    try:
        if args.wipe:
            evidence["wiped_nodes"] = await _wipe(driver)

        for payload in payloads:
            result = await sync_ontology_event(payload)
            if result.get("status") == "ok":
                evidence["written_ok"] += 1
            elif result.get("status") == "skipped":
                evidence["errors"] += 1
            else:
                evidence["errors"] += 1

        first = await _graph_counts(driver)
        evidence["first_pass"] = {
            "nodes": first["nodes"],
            "concepts": first["concepts"],
            "relationships": first["relationships"],
        }
        evidence["missing_in_graph"] = sorted(
            f"{cid}@{owner}" for cid, owner in (expected - first["pairs"])
        )[:20]

        # 第二遍：同一批事件重放，计数必须一模一样（MERGE 幂等）
        for payload in payloads:
            await sync_ontology_event(payload)
        second = await _graph_counts(driver)
        evidence["second_pass"] = {
            "nodes": second["nodes"],
            "concepts": second["concepts"],
            "relationships": second["relationships"],
        }
        evidence["idempotent"] = (
            second["nodes"] == first["nodes"]
            and second["concepts"] == first["concepts"]
            and second["relationships"] == first["relationships"]
        )
        evidence["graph_pairs"] = len(second["pairs"])
    finally:
        await driver.close()

    evidence["elapsed_s"] = round(time.time() - started, 1)
    evidence["ok"] = bool(
        evidence["events"] > 0
        and evidence["errors"] == 0
        and not evidence["missing_in_graph"]
        and evidence["idempotent"]
    )
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从 Postgres 重建 Neo4j 图投影")
    parser.add_argument("--wipe", action="store_true", help="先从图里清空所有节点")
    parser.add_argument(
        "--source",
        choices=["auto", "events", "subtasks"],
        default="auto",
        help="auto=事件优先、子任务补齐；events/subtasks 可强制单一来源",
    )
    parsed = parser.parse_args()
    code = asyncio.run(main(parsed))
    raise SystemExit(code)
