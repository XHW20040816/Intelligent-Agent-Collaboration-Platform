"""Neo4j 图投影的一致性对账与自愈。

Neo4j 在这里不是第二事实源，而是可重建的派生索引：PostgreSQL 的
``outbox_events`` / ``tasks`` / ``subtasks`` 才是事实。既然是派生索引，
"图丢了怎么办"就不该是一个只能靠人工执行脚本回答的问题，而应满足：

1. **可对账**：随时能算出"事实里应该有、图里没有"的节点集合；
2. **可自愈**：缺失时按事实重放，重放走与运行期完全相同的
   ``sync_ontology_event`` / ``sync_task_event``，不另写一套 Cypher；
3. **可证明**：重建后重新对账为 0 缺失，且同一批事实重放两遍计数不变。

本模块负责运行期事件投影出来的两类节点：``agent:{type}`` 概念与
Task/SubTask 执行图。Ontology/文章/证据节点由
``pro.extensions.rebuild_graph_projection`` 从主数据重建，两者互补：
前者补"运行期学过什么"，后者补"业务里定义了什么"。

启动后台对账循环、``/ops/graph`` 运维端点与 ``scripts/neo4j_rebuild.py``
共用同一份实现，避免"脚本能重建、运行期不能"这种只在答辩时成立的路径。
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from loguru import logger
from sqlalchemy import select

from app.config import settings
from app.core.observability import log_swallowed
from app.core.time_utils import iso_utc

LAST_RECONCILE_KEY = "pro:neo4j:last_reconcile"

# 运行期投影的概念前缀：Ontology 主数据的概念不带这个前缀，对账时不能混在一起
AGENT_CONCEPT_PREFIX = "agent:"


def _iso(value: datetime | None) -> str | None:
    return iso_utc(value)


def _key(*parts: Any) -> tuple[str, str]:
    return (str(parts[0] or ""), str(parts[1] or ""))


async def _scalar(session, cypher: str) -> int:
    result = await session.run(cypher)
    row = await result.single()
    return int(row[0]) if row is not None else 0


async def snapshot(driver) -> dict:
    """读图当前的点/边与运行期投影的主体键，用于和事实侧对账。"""
    async with driver.session() as session:
        nodes = await _scalar(session, "MATCH (n) RETURN count(n)")
        concepts = await _scalar(session, "MATCH (c:Concept) RETURN count(c)")
        tasks = await _scalar(session, "MATCH (t:Task) RETURN count(t)")
        rels = await _scalar(session, "MATCH ()-[r]->() RETURN count(r)")
        concept_rows = await session.run(
            "MATCH (c:Concept) WHERE c.concept_id STARTS WITH $prefix "
            "RETURN c.concept_id AS concept_id, c.owner_id AS owner_id",
            prefix=AGENT_CONCEPT_PREFIX,
        )
        concept_pairs = {(r["concept_id"], r["owner_id"]) async for r in concept_rows}
        task_rows = await session.run(
            "MATCH (t:Task) RETURN t.task_id AS task_id, t.owner_id AS owner_id"
        )
        task_pairs = {(r["task_id"], r["owner_id"]) async for r in task_rows}
    return {
        "nodes": nodes,
        "concepts": concepts,
        "agent_concepts": len(concept_pairs),
        "tasks": tasks,
        "relationships": rels,
        "concept_pairs": concept_pairs,
        "task_pairs": task_pairs,
    }


async def _concept_payloads_from_events(db, limit: int) -> list[dict]:
    from app.models.pro import OutboxEvent

    rows = (
        await db.execute(
            select(OutboxEvent.payload)
            .where(OutboxEvent.event_type == "ontology.changed")
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        dict(p)
        for p in rows
        if isinstance(p, dict) and str(p.get("concept_id") or "").startswith(AGENT_CONCEPT_PREFIX)
    ]


async def _concept_payloads_from_subtasks(db, limit: int) -> list[dict]:
    """事件被清理后的兜底：从已完成子任务反推概念键。

    概念键必须与 ``pro.graph._enqueue_node_knowledge_events`` 完全一致
    （``agent:{agent_type}`` + ``owner_id``），否则重建出来的图与运行期
    写入的不是同一批节点，查得到但查不准。
    """
    from app.models.task import SubTask, Task
    from app.pro.graph import _node_agent_type

    rows = (
        await db.execute(
            select(SubTask, Task)
            .join(Task, SubTask.task_id == Task.id)
            .where(SubTask.status == "completed")
            .order_by(SubTask.completed_at.asc())
            .limit(limit)
        )
    ).all()
    payloads: list[dict] = []
    for subtask, task in rows:
        agent_type = _node_agent_type(subtask)
        if not agent_type:
            continue
        payloads.append(
            {
                "concept_id": f"{AGENT_CONCEPT_PREFIX}{agent_type}",
                "name": agent_type,
                "owner_id": task.owner_id or "",
                "task_id": task.id,
                "node_id": str(subtask.node_id or ""),
                "occurred_at": _iso(subtask.completed_at),
            }
        )
    return payloads


async def _task_payloads_from_events(db, limit: int) -> list[dict]:
    from app.models.pro import OutboxEvent

    rows = (
        await db.execute(
            select(OutboxEvent.payload)
            .where(OutboxEvent.event_type == "task.status_changed")
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        dict(p)
        for p in rows
        if isinstance(p, dict) and p.get("task_id") and p.get("owner_id")
    ]


async def _task_payloads_from_db(db, limit: int) -> list[dict]:
    """从 Task/SubTask 直接构造执行图 payload（事件被清理后的兜底）。"""
    from app.models.task import SubTask, Task

    tasks = (
        await db.execute(
            select(Task)
            .where(Task.owner_id.is_not(None))
            .order_by(Task.created_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    if not tasks:
        return []
    task_by_id = {t.id: t for t in tasks}
    subtasks = (
        await db.execute(
            select(SubTask)
            .where(SubTask.task_id.in_(task_by_id))
            .order_by(SubTask.created_at.asc())
        )
    ).scalars().all()

    payloads: list[dict] = []
    for task in tasks:
        payloads.append(
            {
                "task_id": task.id,
                "owner_id": task.owner_id,
                "status": task.status or "unknown",
                "runtime_profile": task.runtime_profile or "flash",
                "engine_version": task.engine_version or "",
                "occurred_at": _iso(task.updated_at),
            }
        )
    for subtask in subtasks:
        task = task_by_id.get(subtask.task_id)
        if task is None:
            continue
        input_data = subtask.input_data or {}
        payloads.append(
            {
                "task_id": task.id,
                "owner_id": task.owner_id,
                "subtask_id": subtask.id,
                "node_id": str(subtask.node_id or ""),
                "agent_type": input_data.get("agent_type"),
                "files": list(input_data.get("files") or []),
                "status": subtask.status or "unknown",
                "occurred_at": _iso(subtask.completed_at or subtask.updated_at),
            }
        )
    return payloads


def _dedupe_concepts(payloads: Iterable[dict]) -> dict[tuple[str, str], dict]:
    result: dict[tuple[str, str], dict] = {}
    for payload in payloads:
        key = _key(payload.get("concept_id"), payload.get("owner_id"))
        if key[0].startswith(AGENT_CONCEPT_PREFIX):
            result.setdefault(key, payload)
    return result


def _dedupe_task_payloads(payloads: Iterable[dict]) -> list[dict]:
    """按 (task_id, subtask_id, owner_id) 去重，保留任务级与子任务级两类 payload。

    不能只按 task_id 去重：任务级 payload 建 Task 节点，子任务级 payload 才建
    SubTask/Agent/File 边，合并掉会让"补图"补出只有任务壳、没有执行血缘的图。
    """
    seen: set[tuple[str, str, str]] = set()
    result: list[dict] = []
    for payload in payloads:
        key = (
            str(payload.get("task_id") or ""),
            str(payload.get("subtask_id") or ""),
            str(payload.get("owner_id") or ""),
        )
        if not key[0] or not key[2] or key in seen:
            continue
        seen.add(key)
        result.append(payload)
    return result


async def expected_payloads(db, *, limit: int | None = None, source: str = "auto") -> dict:
    """事实侧应存在的概念/任务键与用于重放的 payload。

    事件源优先（Worker 当初消费的原始 payload 最精确），子任务/任务表兜底；
    两边按主体键去重，保证"同一节点只重放一次"。``source`` 可强制单一来源，
    用于证据对比（events=只看事件、subtasks=只看业务表）。
    """
    bound = max(1, int(limit or settings.neo4j_reconcile_max_rows or 5000))
    use_events = source in ("auto", "events")
    use_db = source in ("auto", "subtasks")
    concept_events = await _concept_payloads_from_events(db, bound) if use_events else []
    concept_db = await _concept_payloads_from_subtasks(db, bound) if use_db else []
    task_events = await _task_payloads_from_events(db, bound) if use_events else []
    task_db = await _task_payloads_from_db(db, bound) if use_db else []

    concepts = _dedupe_concepts([*concept_events, *concept_db])
    task_payloads = _dedupe_task_payloads([*task_events, *task_db])
    task_keys = {
        _key(p.get("task_id"), p.get("owner_id")) for p in task_payloads if p.get("task_id")
    }
    return {
        "concepts": concepts,
        "tasks": task_keys,
        "task_payloads": task_payloads,
        "counts": {
            "concept_events": len(concept_events),
            "concept_from_db": len(concept_db),
            "task_events": len(task_events),
            "task_from_db": len(task_db),
            "task_payloads": len(task_payloads),
        },
        "truncated": any(
            len(rows) >= bound
            for rows in (concept_events, concept_db, task_events, task_db)
        ),
    }


def _diff(expected: dict, actual: dict) -> dict:
    concept_missing = set(expected["concepts"]) - set(actual["concept_pairs"])
    task_missing = set(expected["tasks"]) - set(actual["task_pairs"])
    concept_extra = set(actual["concept_pairs"]) - set(expected["concepts"])
    task_extra = set(actual["task_pairs"]) - set(expected["tasks"])
    return {
        "missing_concepts": concept_missing,
        "missing_tasks": task_missing,
        "orphan_concepts": concept_extra,
        "orphan_tasks": task_extra,
    }


def _pair_list(pairs: Iterable[tuple[str, str]], limit: int = 20) -> list[str]:
    return sorted(f"{left}@{right}" for left, right in pairs)[:limit]


def _snapshot_public(snap: dict) -> dict:
    return {
        "nodes": snap["nodes"],
        "concepts": snap["concepts"],
        "agent_concepts": snap["agent_concepts"],
        "tasks": snap["tasks"],
        "relationships": snap["relationships"],
    }


async def _remember(result: dict) -> None:
    """把最近一次对账结果写进 Redis，供 /ops/graph 与面板读取。

    观测数据写失败不影响对账本身：图是派生索引，读不到"上次对账时间"
    最多是面板少一行，不该让重建结果回滚。
    """
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        await redis.set(
            LAST_RECONCILE_KEY,
            json.dumps(result, ensure_ascii=False, default=str),
            ex=7 * 86400,
        )
    except Exception as exc:  # noqa: BLE001 - 观测失败不阻断重建
        log_swallowed(__name__, "remember_reconcile", exc, level="debug")


async def last_reconcile() -> dict | None:
    try:
        from app.core.redis_client import get_redis

        redis = await get_redis()
        raw = await redis.get(LAST_RECONCILE_KEY)
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode()
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001 - 读不到就当没有历史
        log_swallowed(__name__, "last_reconcile", exc, level="debug")
        return None


def _driver_or_none():
    from app.pro.extensions import _get_driver, neo4j_available

    if not settings.neo4j_enabled or not neo4j_available():
        return None
    return _get_driver()


async def inspect(db, *, limit: int | None = None, source: str = "auto") -> dict:
    """只读对账：返回事实/图两侧的键与缺失集合，不写图。"""
    if not settings.neo4j_enabled:
        return {"enabled": False, "status": "disabled", "ok": True}
    driver = _driver_or_none()
    if driver is None:
        return {
            "enabled": True,
            "status": "unavailable",
            "ok": False,
            "detail": "NEO4J_ENABLED=true 但 driver/依赖不可用",
        }
    try:
        expected = await expected_payloads(db, limit=limit, source=source)
        actual = await snapshot(driver)
    except Exception as exc:  # noqa: BLE001 - 图/库不可达时如实降级
        logger.warning(f"[Graph] 对账失败: {exc}")
        return {
            "enabled": True,
            "status": "unavailable",
            "ok": False,
            "detail": str(exc)[:300],
        }

    diff = _diff(expected, actual)
    missing_total = len(diff["missing_concepts"]) + len(diff["missing_tasks"])
    if missing_total:
        status = "degraded"
    elif expected["truncated"]:
        # 只扫了窗口内的事实时不能说"全库一致"，如实降级为 partial
        status = "partial"
    else:
        status = "consistent"
    return {
        "enabled": True,
        "status": status,
        "ok": status == "consistent",
        "truncated": expected["truncated"],
        "expected": {
            "concepts": len(expected["concepts"]),
            "tasks": len(expected["tasks"]),
        },
        "graph": _snapshot_public(actual),
        "missing": {
            "concepts": _pair_list(diff["missing_concepts"]),
            "tasks": _pair_list(diff["missing_tasks"]),
            "total": missing_total,
        },
        "orphans": {
            "concepts": _pair_list(diff["orphan_concepts"]),
            "tasks": _pair_list(diff["orphan_tasks"]),
            "total": len(diff["orphan_concepts"]) + len(diff["orphan_tasks"]),
        },
        "source_counts": expected["counts"],
        "checked_at": iso_utc(datetime.now(timezone.utc)),
    }


async def _write_payloads(
    payloads: Iterable[dict], *, sync_concept, sync_task
) -> tuple[int, int]:
    ok = 0
    errors = 0
    for payload in payloads:
        if "concept_id" in payload:
            result = await sync_concept(payload)
        else:
            result = await sync_task(payload)
        if result.get("status") == "ok":
            ok += 1
        else:
            errors += 1
    return ok, errors


async def rebuild(
    db,
    *,
    limit: int | None = None,
    verify: bool = True,
    trigger: str = "manual",
    source: str = "auto",
    sync_concept=None,
    sync_task=None,
) -> dict:
    """按事实补写图投影，并在重放后重新对账证明完整、幂等。

    只补缺失键（MERGE 语义天然幂等），不清空图：清空重来的破坏面太大，
    真正"丢盘"场景由 ``pro.extensions.rebuild_graph_projection`` 从主数据
    重建 Ontology 侧，再调用本函数补齐运行期侧。

    Args:
        limit: 单次读取的事实行上限（默认取配置）。
        verify: 同一批事实重放两遍并断言计数不变（幂等证明）。
        trigger: startup / scheduled / manual / script，仅用于证据标注。
        sync_concept / sync_task: 注入运行期同一个写入函数（脚本/测试用）。
    """
    started = time.time()
    base = {
        "trigger": trigger,
        "started_at": iso_utc(datetime.now(timezone.utc)),
        "written_ok": 0,
        "write_errors": 0,
        "verified": verify,
        "ok": False,
    }
    if not settings.neo4j_enabled:
        return {**base, "status": "disabled", "ok": True, "elapsed_s": 0.0}
    driver = _driver_or_none()
    if driver is None:
        return {
            **base,
            "status": "unavailable",
            "detail": "NEO4J_ENABLED=true 但 driver/依赖不可用",
            "elapsed_s": round(time.time() - started, 2),
        }

    if sync_concept is None or sync_task is None:
        from app.pro.extensions import sync_ontology_event, sync_task_event

        sync_concept = sync_concept or sync_ontology_event
        sync_task = sync_task or sync_task_event

    expected = await expected_payloads(db, limit=limit, source=source)
    if not expected["concepts"] and not expected["tasks"]:
        result = {
            **base,
            "status": "empty_source",
            "ok": True,
            "expected": {"concepts": 0, "tasks": 0},
            "elapsed_s": round(time.time() - started, 2),
        }
        await _remember(result)
        return result

    before = await snapshot(driver)
    diff = _diff(expected, before)
    # 只补缺失：全量重放虽然也幂等，但会在大库上产生无谓写入。
    # 任务侧一旦发现缺 Task 节点，就把该批任务级 + 子任务级 payload 全部重放：
    # 只补 Task 壳会重建出"没有 SubTask/Agent/File 边"的半张图。
    concepts = [expected["concepts"][key] for key in diff["missing_concepts"]]
    tasks = list(expected["task_payloads"]) if diff["missing_tasks"] else []

    written, errors = await _write_payloads(
        concepts, sync_concept=sync_concept, sync_task=sync_task
    )
    written_t, errors_t = await _write_payloads(
        tasks, sync_concept=sync_concept, sync_task=sync_task
    )
    base["written_ok"] = written + written_t
    base["write_errors"] = errors + errors_t

    first = await snapshot(driver)
    first_diff = _diff(expected, first)

    idempotent: bool | None = None
    if verify:
        # 同一批事实重放第二遍：MERGE 必须让点/边计数完全不变
        await _write_payloads(concepts, sync_concept=sync_concept, sync_task=sync_task)
        await _write_payloads(tasks, sync_concept=sync_concept, sync_task=sync_task)
        second = await snapshot(driver)
        idempotent = _snapshot_public(first) == _snapshot_public(second)

    missing_total = len(first_diff["missing_concepts"]) + len(first_diff["missing_tasks"])
    result = {
        **base,
        "status": "ok" if missing_total == 0 and base["write_errors"] == 0 else "degraded",
        "expected": {
            "concepts": len(expected["concepts"]),
            "tasks": len(expected["tasks"]),
        },
        "source_counts": expected["counts"],
        "truncated": expected["truncated"],
        "before": _snapshot_public(before),
        "after": _snapshot_public(first),
        "missing": {
            "concepts": _pair_list(first_diff["missing_concepts"]),
            "tasks": _pair_list(first_diff["missing_tasks"]),
            "total": missing_total,
        },
        "idempotent": idempotent,
    }
    result["ok"] = bool(
        result["status"] == "ok"
        and not result["truncated"]
        and (idempotent is not False)
    )
    result["elapsed_s"] = round(time.time() - started, 2)
    await _remember(result)
    return result


async def auto_reconcile(db, *, trigger: str = "scheduled") -> dict:
    """只补缺失、不清图的自动对账；供启动与周期任务调用。"""
    if not settings.neo4j_enabled:
        return {"status": "disabled", "ok": True, "trigger": trigger}
    state = await inspect(db)
    if state.get("status") in ("disabled", "unavailable"):
        return {**state, "trigger": trigger}
    if state.get("missing", {}).get("total", 0) == 0:
        return {**state, "trigger": trigger, "repaired": 0}
    logger.warning(
        f"[Graph] 检测到运行期图投影缺失 {state['missing']['total']} 个节点，开始自动补写"
    )
    result = await rebuild(db, verify=False, trigger=trigger)
    result["trigger"] = trigger
    return result
