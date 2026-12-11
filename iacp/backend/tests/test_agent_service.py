"""Agent 服务层关键路径回归。

覆盖 agent_service 的核心语义：
- 心跳判定：无心跳/超时 → offline 并触发索引重建调度；新鲜心跳保持状态；
  tz-aware 心跳时间戳必须归一化为 naive
- 批量状态刷新：10 秒节流、force 绕过节流、变更计数与调度触发
- 状态写辅助：busy/online（清 last_error）/error（last_error 截断 1000）
- 索引重建：单飞调度合并（重建期间的新请求只置补跑标记）、模块导入失败静默跳过
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.config import settings
from app.core import redis_client
from app.db import async_session, engine
from app.models.agent import Agent
from app.services import agent_service

SUFFIX = uuid.uuid4().hex[:8]


@pytest_asyncio.fixture(autouse=True)
async def _reset_module_state_and_db():
    """重置模块级全局（调度任务/节流时钟）与 Redis 连接池，测试后清理本文件数据。"""
    agent_service._rebuild_task = None
    agent_service._rebuild_pending = False
    agent_service._last_status_refresh = 0.0
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    async with async_session() as db:
        await db.execute(delete(Agent).where(Agent.name.like(f"svc-{SUFFIX}-%")))
        await db.commit()
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    agent_service._rebuild_task = None
    agent_service._rebuild_pending = False
    agent_service._last_status_refresh = 0.0


async def _make_agent(
    db,
    status: str = "online",
    heartbeat_age_seconds: float | None = 1.0,
) -> Agent:
    if heartbeat_age_seconds is None:
        hb = None
    else:
        hb = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=heartbeat_age_seconds
        )
    agent = Agent(
        name=f"svc-{SUFFIX}-{uuid.uuid4().hex[:6]}",
        type="local",
        endpoint="http://127.0.0.1:9",
        status=status,
        capabilities=["demo"],
        last_heartbeat=hb,
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


@pytest.mark.asyncio
async def test_heartbeat_none_marks_offline(monkeypatch):
    """无心跳的在线 Agent 判定 offline、落库并调度索引重建。"""
    scheduled = []
    monkeypatch.setattr(
        agent_service, "schedule_discovery_index_rebuild", lambda: scheduled.append(1)
    )
    async with async_session() as db:
        agent = await _make_agent(db, status="online", heartbeat_age_seconds=None)
        state = await agent_service.check_heartbeat_and_update(db, agent)
        assert state == "offline"
        assert agent.status == "offline"
        assert len(scheduled) == 1


@pytest.mark.asyncio
async def test_heartbeat_timeout_marks_offline(monkeypatch):
    """超过 agent_offline_timeout 未心跳 → offline 且重建调度。"""
    monkeypatch.setattr(settings, "agent_offline_timeout", 60)
    scheduled = []
    monkeypatch.setattr(
        agent_service, "schedule_discovery_index_rebuild", lambda: scheduled.append(1)
    )
    async with async_session() as db:
        agent = await _make_agent(db, status="busy", heartbeat_age_seconds=120)
        state = await agent_service.check_heartbeat_and_update(db, agent)
        assert state == "offline"
        assert agent.status == "offline"
        assert len(scheduled) == 1


@pytest.mark.asyncio
async def test_heartbeat_fresh_keeps_status(monkeypatch):
    """心跳在超时窗口内：保持原状态，不触发重建调度。"""
    monkeypatch.setattr(settings, "agent_offline_timeout", 90)
    scheduled = []
    monkeypatch.setattr(
        agent_service, "schedule_discovery_index_rebuild", lambda: scheduled.append(1)
    )
    async with async_session() as db:
        agent = await _make_agent(db, status="busy", heartbeat_age_seconds=5)
        state = await agent_service.check_heartbeat_and_update(db, agent)
        assert state == "busy"
        assert agent.status == "busy"
        assert scheduled == []


@pytest.mark.asyncio
async def test_heartbeat_aware_datetime_normalized(monkeypatch):
    """tz-aware 心跳时间戳必须被归一化为 naive 后参与判定（不允许抛 TypeError）。

    PG 的 TIMESTAMP 列在入库层就拒绝 aware datetime，因此这里用内存构造的
    ORM 对象验证服务层的 _ensure_naive 归一化：新鲜 aware 心跳应判定为 online
    且不触发写库/commit。
    """
    monkeypatch.setattr(settings, "agent_offline_timeout", 90)
    agent = Agent(
        name=f"svc-{SUFFIX}-{uuid.uuid4().hex[:6]}",
        type="local",
        endpoint="http://127.0.0.1:9",
        status="online",
        last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    # 直接调用：新鲜心跳路径不 commit，内存对象即可完成判定（db 参数不会用到）
    state = await agent_service.check_heartbeat_and_update(None, agent)
    assert state == "online"


@pytest.mark.asyncio
async def test_refresh_all_agent_status_throttle_and_force():
    """批量刷新默认 10s 节流（第二次返回 0），force=True 绕过节流。"""
    async with async_session() as db:
        for _ in range(2):
            await _make_agent(db, status="online", heartbeat_age_seconds=9999)
        changed = await agent_service.refresh_all_agent_status(db)
        assert changed == 2

        # 节流窗口内再次调用：直接返回 0，不写库
        changed_second = await agent_service.refresh_all_agent_status(db)
        assert changed_second == 0

        # 新增超时 Agent 后 force 刷新：绕过节流并统计到新变更
        await _make_agent(db, status="online", heartbeat_age_seconds=9999)
        changed_force = await agent_service.refresh_all_agent_status(db, force=True)
        assert changed_force == 1


@pytest.mark.asyncio
async def test_refresh_skips_fresh_heartbeat():
    """心跳新鲜的 Agent 不会被批量刷新误判 offline。"""
    async with async_session() as db:
        await _make_agent(db, status="online", heartbeat_age_seconds=1)
        changed = await agent_service.refresh_all_agent_status(db, force=True)
        assert changed == 0


@pytest.mark.asyncio
async def test_activate_all_agents_only_approves_pending():
    """批量审批只把 pending 置 online，不复活 offline/error，也不伪造心跳。"""
    async with async_session() as db:
        pending = await _make_agent(db, status="pending", heartbeat_age_seconds=1)
        pending2 = await _make_agent(db, status="pending", heartbeat_age_seconds=1)
        hb_by_id = {pending.id: pending.last_heartbeat, pending2.id: pending2.last_heartbeat}
        offline = await _make_agent(db, status="offline", heartbeat_age_seconds=None)
        # 限定只审批本用例创建的 pending，避免改动开发库里真实的 pending Agent
        count = await agent_service.activate_all_agents(
            db, agent_ids=[pending.id, pending2.id]
        )
        assert count == 2
        fresh = await db.execute(
            select(Agent).where(Agent.name.like(f"svc-{SUFFIX}-%"))
        )
        for agent in fresh.scalars().all():
            if agent.id == offline.id:
                assert agent.status == "offline", "离线 Agent 不应被 UI 复活"
                assert agent.last_heartbeat is None
            else:
                assert agent.status == "online"
                # 审批不刷新心跳时间，健康状态仍由真实心跳决定
                assert agent.last_heartbeat == hb_by_id[agent.id]


@pytest.mark.asyncio
async def test_list_online_agents_excludes_offline():
    """在线列表只返回 online/busy，offline/error 不可见。"""
    async with async_session() as db:
        online = await _make_agent(db, status="online", heartbeat_age_seconds=1)
        await _make_agent(db, status="offline", heartbeat_age_seconds=None)
        await _make_agent(db, status="error", heartbeat_age_seconds=1)
        rows = await agent_service.list_online_agents(db)
        # 开发库可能同时运行着真实 Agent，只断言本测试造的数据
        rows = [r for r in rows if str(r.get("name", "")).startswith(f"svc-{SUFFIX}-")]
        ids = [r["id"] for r in rows]
        assert online.id in ids
        assert len(ids) == 1
        assert set(rows[0].keys()) == {"id", "name", "type", "capabilities"}


@pytest.mark.asyncio
async def test_get_agent_present_and_missing():
    async with async_session() as db:
        agent = await _make_agent(db, status="online", heartbeat_age_seconds=1)
        got = await agent_service.get_agent(db, agent.id)
        assert got is not None
        assert got["endpoint"] == "http://127.0.0.1:9"
        assert got["capabilities"] == ["demo"]
        missing = await agent_service.get_agent(db, "no-such-agent-id")
        assert missing is None


@pytest.mark.asyncio
async def test_set_agent_state_helpers():
    """busy/online（清空 last_error）/error（last_error 截断 1000 字符）。"""
    async with async_session() as db:
        agent = await _make_agent(db, status="online", heartbeat_age_seconds=1)

        assert await agent_service.set_agent_busy(db, agent.id) is True
        await db.refresh(agent)
        assert agent.status == "busy"

        assert await agent_service.set_agent_error(db, agent.id, "x" * 1500) is True
        await db.refresh(agent)
        assert agent.status == "error"
        assert len(agent.last_error) == 1000

        assert await agent_service.set_agent_online(db, agent.id) is True
        await db.refresh(agent)
        assert agent.status == "online"
        assert agent.last_error is None

        # 心跳已过期：说明进程掉线，不能恢复成 online
        stale = await _make_agent(db, status="busy", heartbeat_age_seconds=600)
        assert await agent_service.set_agent_online(db, stale.id) is True
        await db.refresh(stale)
        assert stale.status == "offline"

        # 完全没有心跳：同样视为掉线
        never = await _make_agent(db, status="busy", heartbeat_age_seconds=None)
        assert await agent_service.set_agent_online(db, never.id) is True
        await db.refresh(never)
        assert never.status == "offline"

        assert await agent_service.set_agent_busy(db, "no-such-id") is False
        assert await agent_service.set_agent_online(db, "no-such-id") is False
        assert await agent_service.set_agent_error(db, "no-such-id") is False


@pytest.mark.asyncio
async def test_schedule_coalesces_concurrent_requests(monkeypatch):
    """重建期间到达的新请求只置补跑标记：单飞 worker 会连跑两轮后退出，不丢更新。"""
    calls = []

    # build_index 经 asyncio.to_thread 调用，必须是同步函数；
    # 第一轮重建期间模拟一次新的变更请求（等价于 schedule 的 pending 置位）
    def fake_build_index(agent_dicts):
        calls.append(agent_dicts)
        if len(calls) == 1:
            agent_service._rebuild_pending = True

    monkeypatch.setattr("app.core.agent_discovery.build_index", fake_build_index)
    async with async_session() as db:
        agent = await _make_agent(db, status="online", heartbeat_age_seconds=1)

        agent_service.schedule_discovery_index_rebuild()
        assert agent_service._rebuild_task is not None

        task = agent_service._rebuild_task
        await asyncio.wait_for(asyncio.shield(task), timeout=10)
        assert len(calls) == 2  # 第二轮补跑已完成
        # 开发库可能混有真实 Agent，只确认本测试的 Agent 进入了两轮索引
        assert all(any(a["id"] == agent.id for a in batch) for batch in calls)
        assert agent_service._rebuild_task is None
        assert agent_service._rebuild_pending is False


def test_schedule_without_running_loop_is_noop():
    """无事件循环（如模块导入期调用）时静默返回，不抛 RuntimeError。"""
    agent_service._rebuild_task = None
    agent_service.schedule_discovery_index_rebuild()
    assert agent_service._rebuild_task is None


@pytest.mark.asyncio
async def test_rebuild_index_swallows_unexpected_error(monkeypatch):
    """非预期异常（如 embedding 模型初始化失败）也只在索引旁路留痕，不外抛。"""

    def boom(agent_dicts):
        raise ValueError("bad embedding model")

    monkeypatch.setattr("app.core.agent_discovery.build_index", boom)
    async with async_session() as db:
        await _make_agent(db, status="online", heartbeat_age_seconds=1)
        await agent_service.rebuild_discovery_index(db)  # 不应抛出


@pytest.mark.asyncio
async def test_rebuild_index_swallows_runtime_error():
    """索引构建抛 RuntimeError 只记日志，不影响调用方（邮件式旁路容错）。"""
    # build_index 经 asyncio.to_thread 调用，必须是同步函数
    def boom(agent_dicts):
        raise RuntimeError("model load failed")

    monkeypatch_ok = pytest.MonkeyPatch()
    monkeypatch_ok.setattr("app.core.agent_discovery.build_index", boom)
    try:
        async with async_session() as db:
            await _make_agent(db, status="online", heartbeat_age_seconds=1)
            await agent_service.rebuild_discovery_index(db)  # 不应抛出
    finally:
        monkeypatch_ok.undo()
