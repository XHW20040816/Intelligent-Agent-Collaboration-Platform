"""性质（property-based）不变量测试：取消 / 重投递 / 幂等重放。

为什么补这三个而不是再加 200 个 mock 用例
------------------------------------------
"崩溃续跑"这个卖点的失效面不在"某个函数返回了什么"，而在三条**状态机
不变量**是否在任意投递顺序、任意崩溃点上成立：

1. 取消（cancel）：取消是吸收态。无论同一条取消命令被投递几次、任务原本
   停在哪个状态、信封是否伪造，任务都只能收敛到 cancelled，且**已经完成
   的节点永远不会被取消回头**——重复取消把 completed 写成 cancelled，就是
   "续跑"变成"重跑"的直接原因。
2. 重投递（redelivery）：Kafka 至少一次语义下同一条事件会被投多次。
   Outbox 必须做到：没真投出去就不许标 published（否则事件丢了）、同一
   event_id 的书信封逐字节稳定（否则消费端去重失效）、重试次数单调且
   有上界（否则必崩任务无限重投）、事件最终一定收敛到 published/failed
   而不永久卡在 pending。
3. 幂等重放（idempotent replay）：同一业务键（execution_id + node_id +
   invocation_seq）被重放任意多次，只能有一个执行者拿到执行权；重放不得
   把 completed/failed 改回 processing，不得刷新 expires_at 与 request_hash
   ——否则"重放不产生重复副作用"这句承诺不成立（真实执行会被重新拉起）。

用例数量是按语义覆盖算的（每条性质用 hypothesis 生成几十组输入），不是
按行覆盖率堆的：这里刻意不 mock 业务逻辑，只在系统边界（Redis 信号、
Kafka 发布、执行入口）放可观测的替身，断言针对真实状态机。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.base import Base
from app.models.pro import IdempotencyRecord, OutboxEvent, ProCheckpoint
from app.models.task import SubTask, Task
from app.pro import outbox as outbox_mod
from app.pro.bus import EventBusUnavailable
from app.pro.idempotency import (
    begin,
    build_key,
    complete,
    fail,
    get_record,
    request_hash,
)
from app.pro.outbox import TOPIC_BY_EVENT, enqueue, relay_once

# 子任务状态全集（与 models/task.py + cancel/fail 分支里出现的字面量一致）
IN_FLIGHT_SUB = ("pending", "waiting", "running", "healing", "verifying")
FINISHED_SUB = ("completed", "failed", "cancelled")
ALL_SUB = IN_FLIGHT_SUB + FINISHED_SUB

# 三个用例都跑在独立 SQLite 文件上：不依赖 PostgreSQL / Redis，
# 也就不会因为"测试机没起中间件"而把不变量测试变成 skip。
_CASES = hyp_settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _fresh_db(tmp_path, tag: str):
    """每个 example 一个独立库文件：性质之间不共享任何一行数据。

    只建这四条不变量用得到的表（tasks / subtasks / outbox_events /
    idempotency_records）：SQLite 默认不开外键约束，指向 intents/agents 的
    FK 只是 DDL 里的装饰，不必为此把 35 张表全建一遍。
    """
    path = tmp_path / f"inv-{tag}-{uuid.uuid4().hex}.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}", poolclass=NullPool
    )
    tables = [
        Task.__table__,
        SubTask.__table__,
        OutboxEvent.__table__,
        IdempotencyRecord.__table__,
        ProCheckpoint.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ─── 1. 取消：吸收态 + 已完成节点保全 + 副作用恰好一次 ─────────────────


@given(
    task_status=st.sampled_from(["pending", "running", "cancelled", "completed", "failed"]),
    sub_statuses=st.lists(st.sampled_from(ALL_SUB), max_size=4),
    envelope_owner=st.sampled_from([None, "u-1", "intruder"]),
    deliveries=st.integers(min_value=1, max_value=3),
)
@_CASES
def test_cancel_is_absorbing_and_never_undoes_finished_work(
    tmp_path, monkeypatch, task_status, sub_statuses, envelope_owner, deliveries
):
    """不变量：

    - 只有 pending/running 的任务可被取消，其余状态一律不动（取消不可逆、
      也不需要"再取消一次"）；
    - 已被受理的取消，无论重复投递多少次，Redis 取消信号只写一次（副作用
      恰好一次），状态恒为 cancelled（吸收态）；
    - 取消只覆盖"在飞"的子任务，completed/failed 永远是 completed/failed
      ——这是"续跑不重跑已完成节点"的前提；
    - 信封 owner 与任务不符时整条命令被丢弃，库与信号都不动；
    - 取消落库之后再来的执行命令，不能把任务重新拉起来。
    """
    asyncio.run(
        _cancel_scenario(
            tmp_path, monkeypatch, task_status, sub_statuses, envelope_owner, deliveries
        )
    )


async def _cancel_scenario(
    tmp_path, monkeypatch, task_status, sub_statuses, envelope_owner, deliveries
):
    from app.workers import pro_worker

    engine, session_factory = await _fresh_db(tmp_path, "cancel")
    signals: list[str] = []
    started: list[str] = []

    async def fake_signal(task_id: str) -> bool:
        signals.append(task_id)
        return True

    async def fake_run(task_id: str, *, preclaimed: bool = False) -> None:
        started.append(task_id)

    # 边界替身：Redis 取消信号 / 执行入口。业务判断全部走真实代码。
    monkeypatch.setattr(pro_worker, "signal_cancel", fake_signal)
    monkeypatch.setattr(pro_worker, "run_pro_execution", fake_run)
    monkeypatch.setattr("app.db.async_session", session_factory)

    task_id = f"t-{uuid.uuid4().hex[:10]}"
    execution_id = f"exec-{uuid.uuid4().hex[:10]}"
    async with session_factory() as db:
        db.add(
            Task(
                id=task_id,
                owner_id="u-1",
                status=task_status,
                runtime_profile="pro",
                engine_version="pro-langgraph-v1",
                execution_id=execution_id,
                state_version=3,
            )
        )
        for index, status in enumerate(sub_statuses):
            db.add(
                SubTask(
                    id=f"{task_id}-s{index}",
                    task_id=task_id,
                    node_id=f"{index:02d}",
                    status=status,
                    priority=3,
                )
            )
        await db.commit()

    def envelope(**payload):
        body = {"runtime_profile": "pro", "task_id": task_id}
        body.update(payload)
        if envelope_owner is not None:
            body["owner_id"] = envelope_owner
        return {"payload": body}

    # ① 过期 execution 的命令必须被丢弃（旧事件重放不能拉起新任务）
    await pro_worker._handle_requested(envelope(execution_id=f"exec-stale-{uuid.uuid4().hex[:6]}"))

    # ② 有效命令：只有"归属合法 + 任务还在 pending/running"才放行
    await pro_worker._handle_requested(
        envelope(execution_id=execution_id, state_version=3)
    )
    owner_ok = envelope_owner in (None, "u-1")
    active = task_status in ("pending", "running")
    assert started == ([task_id] if (owner_ok and active) else [])

    # ③ 放行后执行入口会把任务置为 running（这里手工模拟该副作用）。
    # 本层对"同一 execution 的重复执行命令"不做去重：gate 允许 running 状态
    # 再次放行，防重完全压在下游 run_pro_execution 的 Redis 执行锁上。此处
    # 不写死该现状（否则将来在网关补去重反而被测试判红），只保证下面第 ⑤ 步
    # 的"取消后不可复活"——那才是崩溃续跑真正的风险面。
    if started:
        async with session_factory() as db:
            task = await db.get(Task, task_id)
            task.status = "running"
            await db.commit()

    # ④ 连续投递 deliveries 次取消命令
    for _ in range(deliveries):
        await pro_worker._handle_cancel(envelope())

    async with session_factory() as db:
        task = await db.get(Task, task_id)
        rows = (
            await db.execute(
                select(SubTask)
                .where(SubTask.task_id == task_id)
                .order_by(SubTask.node_id)
            )
        ).scalars().all()
        final_status = task.status
        final_subs = [row.status for row in rows]

    accepted = owner_ok and task_status in ("pending", "running")

    if not accepted:
        # 伪造/错档/终态任务：整条取消命令是空操作
        assert final_status == task_status
        assert final_subs == sub_statuses
        assert signals == []
    else:
        assert final_status == "cancelled"
        # 取消只翻转"在飞"的子任务，finished 集合逐项保持不变
        assert final_subs == [
            "cancelled" if status in IN_FLIGHT_SUB else status
            for status in sub_statuses
        ]
        # 至少一次投递下，取消信号（副作用）恰好写一次
        assert signals == [task_id]

    # ⑤ 取消之后任何执行命令都不能复活任务
    await pro_worker._handle_requested(
        envelope(execution_id=execution_id, state_version=3)
    )
    assert started == ([task_id] if (owner_ok and active) else [])

    await engine.dispose()


# ─── 2. 重投递：至少一次投递下不丢事件、不重复发布、不卡死 ──────────────


@given(
    n_events=st.integers(min_value=1, max_value=3),
    rounds=st.integers(min_value=1, max_value=12),
    bus_pattern=st.lists(st.booleans(), min_size=1, max_size=8),
)
@_CASES
def test_redelivery_keeps_event_identity_and_converges(
    tmp_path, monkeypatch, n_events, rounds, bus_pattern
):
    """不变量（事件总线"至少一次"语义下）：

    - 没有真正 publish 成功，就绝不允许把事件标成 published（丢事件）；
    - published 之后不会退回 pending、不会再次投递（除崩溃回写失败，那种
      情况按 event_id 去重，见下一条）；
    - 同一 event_id 的每次投递，信封内容逐字节相同 —— 消费端去重的前提；
    - retry_count 单调不减且有上界 max_retries，超过即收敛为 failed（避免
      必崩任务无限重投）；
    - 轮数足够时不存在永久 pending 的事件（既不丢也不卡）。
    """
    asyncio.run(
        _redelivery_scenario(tmp_path, monkeypatch, n_events, rounds, bus_pattern)
    )


async def _redelivery_scenario(tmp_path, monkeypatch, n_events, rounds, bus_pattern):
    engine, session_factory = await _fresh_db(tmp_path, "relay")

    # 可控时钟：退避/租约都是"未来时间"，不推进时钟第二轮就认领不到任何行
    clock = {"now": _now()}
    monkeypatch.setattr(outbox_mod, "utcnow", lambda: clock["now"])

    attempts: list[dict] = []

    async def fake_publish(topic: str, key: str, envelope: dict) -> None:
        index = len(attempts)
        broken = bus_pattern[index % len(bus_pattern)]
        attempts.append(
            {
                "topic": topic,
                "key": key,
                # 深拷贝成纯 JSON：任何原地修改都会被下一次快照比出来
                "envelope": json.loads(json.dumps(envelope, default=str)),
                "broken": broken,
            }
        )
        if broken:
            raise EventBusUnavailable("kafka down")

    monkeypatch.setattr(outbox_mod, "publish", fake_publish)

    event_ids: list[str] = []
    async with session_factory() as db:
        for index in range(n_events):
            event_id = f"ev-{index}-{uuid.uuid4().hex[:8]}"
            event_ids.append(event_id)
            enqueue(
                db,
                event_id=event_id,
                event_type="execution.requested",
                aggregate_id=f"task-{index}",
                partition_key=f"task-{index}",
                payload={"task_id": f"task-{index}", "state_version": 1},
            )
        await db.commit()

    history: dict[str, list[dict]] = {event_id: [] for event_id in event_ids}
    for _ in range(rounds):
        async with session_factory() as db:
            await relay_once(db)
            rows = (await db.execute(select(OutboxEvent))).scalars().all()
            snapshot = {
                row.event_id: {
                    "status": row.status,
                    "retry": int(row.retry_count or 0),
                    "published_at": row.published_at,
                    "last_error": row.last_error,
                    "available_at": row.available_at,
                }
                for row in rows
            }
        for event_id, state in snapshot.items():
            history[event_id].append(state)
        # 推进 120s：超过最大退避（60s）与租约（60s），下一轮必然可认领
        clock["now"] = clock["now"] + timedelta(seconds=120)

    assert len(attempts) <= rounds * n_events, "投递次数必须有界：不得超过轮数 × 事件数"
    assert {item["topic"] for item in attempts} <= set(TOPIC_BY_EVENT.values())

    for event_id in event_ids:
        states = history[event_id]
        statuses = [state["status"] for state in states]
        retries = [state["retry"] for state in states]

        # 重试次数单调不减 + 有上界
        assert retries == sorted(retries)
        assert all(retry <= settings.outbox_max_retries for retry in retries)

        # published 是吸收态：标了之后不退回 pending
        for before, after in zip(statuses, statuses[1:], strict=False):
            if before == "published":
                assert after == "published", "已发布事件不得退回重新投递"

        for state in states:
            if state["status"] == "published":
                assert state["published_at"] is not None
                assert state["last_error"] is None
            if state["status"] == "failed":
                assert state["retry"] >= settings.outbox_max_retries, (
                    "只有重试到上限（或未知事件类型）才允许判 failed"
                )

        # 该事件的每次投递：信封完全一致（event_id / payload / occurred_at 都不许变）
        sent = [
            item["envelope"] for item in attempts
            if item["envelope"].get("event_id") == event_id
        ]
        assert sent, f"事件 {event_id} 从未被投递"
        assert all(envelope == sent[0] for envelope in sent), "重复投递的信封必须逐字节稳定"

        # 投递次数 == 失败次数 + 是否最终成功：既不多投也不漏投
        expected_attempts = retries[-1] + (1 if statuses[-1] == "published" else 0)
        assert len(sent) == expected_attempts

        # 轮数足够时必然收敛，不允许永久 pending
        if rounds >= settings.outbox_max_retries + 1:
            assert statuses[-1] in ("published", "failed")

    await engine.dispose()


# ─── 3. 幂等重放：恰好一个执行者、状态单向、窗口不被刷新 ────────────────


@given(
    ops=st.lists(
        st.sampled_from(["begin", "replay", "complete", "fail", "replay"]),
        min_size=1,
        max_size=8,
    ),
    payload=st.dictionaries(
        st.text(alphabet="abcdefgh节点_0123456789", min_size=1, max_size=8),
        st.text(max_size=12),
        max_size=4,
    ),
)
@_CASES
def test_idempotent_replay_has_exactly_one_winner(tmp_path, ops, payload):
    """不变量（同一业务键被重放任意多次）：

    - 整个重放序列里，"首次获得执行权"恰好发生一次：崩溃续跑不会把同一个
      节点再真跑一遍；
    - 记录行数恒为 1（唯一约束就是去重边界）；
    - 状态只允许 processing → completed/failed 单向推进；begin/replay 永远
      不会把终态改回 processing；
    - 重放不得刷新 expires_at、不得覆盖 request_hash —— 幂等窗口与"是不是
      同一个请求"的判据都不能被重放者改写；
    - 重放读得到既有结果/失败原因（result_ref），而不是当作首次执行；
    - request_hash 与键的插入顺序无关（否则同一 payload 换个序列化顺序就
      会被当成新请求，幂等直接失效）。
    """
    asyncio.run(_idempotency_scenario(tmp_path, ops, payload))


async def _idempotency_scenario(tmp_path, ops, payload):
    engine, session_factory = await _fresh_db(tmp_path, "idem")
    key = build_key("exec-abc", "node-1", 0)
    digest = request_hash(payload)

    # 同一个 payload 换一种键顺序，必须得到同一个请求哈希
    reordered = dict(reversed(list(payload.items())))
    assert request_hash(reordered) == digest
    assert request_hash(json.loads(json.dumps(payload))) == digest

    winners = 0
    frozen_expiry = None
    frozen_hash = None
    expected_status = None
    expected_result: dict = {}

    for index, op in enumerate(ops):
        async with session_factory() as db:
            record, first = await begin(
                db, key, req_hash=digest, owner_id="u-1", ttl_days=7
            )
            assert record is not None

            if first:
                winners += 1
                frozen_expiry = record.expires_at
                frozen_hash = record.request_hash
                assert frozen_hash == digest
            else:
                # 重放：不得刷新窗口、不得改写请求指纹、不得把终态改回 processing
                assert record.request_hash == frozen_hash
                assert record.expires_at == frozen_expiry
                if expected_status in ("completed", "failed"):
                    assert record.status == expected_status
                    assert (record.result_ref or {}) == expected_result

            if op == "complete":
                await complete(db, key, {"node": "node-1", "seq": index})
                expected_status = "completed"
                expected_result = {"node": "node-1", "seq": index}
            elif op == "fail":
                await fail(db, key, f"崩溃于第 {index} 步")
                expected_status = "failed"
                expected_result = {"error": f"崩溃于第 {index} 步"}
            else:
                # begin / replay 只读：状态必须停在原处
                expected_status = record.status
                expected_result = dict(record.result_ref or {})

            await db.commit()
            fresh = await get_record(db, key)
            count = (
                await db.execute(select(func.count()).select_from(IdempotencyRecord))
            ).scalar_one()

        assert count == 1, "同一业务键只能有一行幂等记录"
        assert fresh.status == expected_status
        if op in ("complete", "fail"):
            assert (fresh.result_ref or {}) == expected_result
        assert fresh.request_hash == frozen_hash
        assert fresh.expires_at == frozen_expiry

    assert winners == 1, "重放序列里必须恰好只有一个执行者拿到执行权"

    # 额外的一次纯重放：幂等记录不得因为"又有人来问"而变化
    async with session_factory() as db:
        before = await get_record(db, key)
        snapshot = (before.status, dict(before.result_ref or {}), before.expires_at)
        record, first = await begin(db, key, req_hash=digest, owner_id="u-1", ttl_days=7)
        await db.commit()
        after = await get_record(db, key)
        assert first is False
        assert (after.status, dict(after.result_ref or {}), after.expires_at) == snapshot

    await engine.dispose()


@given(
    writes=st.lists(
        st.tuples(st.integers(min_value=0, max_value=6), st.text(max_size=6)),
        min_size=1,
        max_size=8,
    ),
)
@_CASES
def test_checkpoint_state_version_never_goes_backwards(tmp_path, writes):
    """不变量（Checkpoint 恢复依据，崩溃续跑的落脚点）：

    - 同一 execution 的 state_version 只增不减：陈旧的迟到回写（崩溃前那次
      执行没死透、收尾晚于看门狗重投）不能把已推进的快照覆盖回旧状态；
    - 相同版本允许覆盖（一次执行内多个节点共用一个版本，后写的是更新的）；
    - 恢复出来的图状态必须与「最后一个版本不低于现有版本的那次写入」一致，
      即旧状态永远不会复活——否则 current_node 退回上一步，同一个节点会被
      重跑一遍，正是"续跑不重跑"要防的事。
    """
    asyncio.run(_checkpoint_scenario(tmp_path, writes))


async def _checkpoint_scenario(tmp_path, writes):
    from app.pro import checkpoint as checkpoint_store

    engine, session_factory = await _fresh_db(tmp_path, "ckpt")
    execution_id = f"exec-{uuid.uuid4().hex[:10]}"

    # 期望模型：与 save() 的语义逐字对应（版本前进才写，同版本覆盖）
    expected_version = None
    expected_tag = None

    for index, (version, tag) in enumerate(writes):
        async with session_factory() as db:
            await checkpoint_store.save(
                db,
                execution_id=execution_id,
                task_id=f"t-{index}",
                state_version=version,
                state={"tag": tag},
                engine_version="pro-langgraph-v1",
            )
            loaded = await checkpoint_store.load(db, execution_id)

        assert loaded is not None
        if expected_version is None or version >= expected_version:
            expected_version = version
            expected_tag = tag

        # 快照版本单调不回退，且与期望模型一致
        assert loaded["state_version"] == expected_version
        assert loaded["tag"] == expected_tag, "陈旧写入不得覆盖已前进的图状态"

    # 反向压实：把最小版本再写一次，快照必须纹丝不动
    lowest = min(version for version, _tag in writes)
    async with session_factory() as db:
        await checkpoint_store.save(
            db,
            execution_id=execution_id,
            task_id="t-stale",
            state_version=lowest - 1,
            state={"tag": "回退"},
            engine_version="pro-langgraph-v1",
        )
        loaded = await checkpoint_store.load(db, execution_id)
    assert loaded["state_version"] == expected_version
    assert loaded["tag"] == expected_tag

    await engine.dispose()


@given(
    task_version=st.integers(min_value=0, max_value=8),
    restored_version=st.integers(min_value=0, max_value=8),
    node_results=st.dictionaries(
        st.text(min_size=1, max_size=3), st.just("completed"), max_size=4
    ),
)
@_CASES
def test_state_checkpoint_never_regresses_when_task_row_lags(
    monkeypatch, task_version, restored_version, node_results
):
    """不变量（续跑写快照不能因 task.state_version 重新起算而丢状态）：

    续跑时 ``_new_state`` 把快照里的 state_version 恢复进内存图状态，而
    task.state_version 是从数据库行重新起算的，完全可能低于已落盘版本。
    此时若只用 ``task.state_version`` 作写入版本，checkpoint 的单调守卫会把
    这次写入判成"回退"而整段丢弃——真实故障表现是续跑后已完成的节点从
    node_results 里消失（test_dual_profile 的 resume 用例就是这么被发现的）。

    因此写入版本必须是「任务行」与「内存图状态」的较大值，且不低于恢复版本。
    """
    from types import SimpleNamespace

    from app.pro import checkpoint as checkpoint_store
    from app.pro import graph as graph_mod

    captured: dict = {}

    async def fake_save(
        db,
        *,
        execution_id,
        task_id,
        state_version,
        state,
        engine_version="",
    ):
        captured.update(
            execution_id=execution_id,
            state_version=state_version,
            state=state,
        )
        return None

    monkeypatch.setattr(checkpoint_store, "save", fake_save)

    task = SimpleNamespace(
        id="t-1",
        execution_id="exec-1",
        state_version=task_version,
        engine_version="pro-langgraph-v1",
    )
    state = {"state_version": restored_version, "node_results": dict(node_results)}

    asyncio.run(graph_mod.state_checkpoint(None, task, state))

    assert captured["state_version"] == max(task_version, restored_version)
    assert captured["state_version"] >= restored_version
    # 图状态与落盘快照的版本必须一致，否则下一次 max() 又算回旧值
    assert captured["state"]["state_version"] == captured["state_version"]
    # 已完成的节点结果原样带出，不得因为版本对齐而丢内容
    assert captured["state"]["node_results"] == dict(node_results)


if __name__ == "__main__":  # pragma: no cover - 手工执行入口
    raise SystemExit(pytest.main([__file__, "-q"]))
