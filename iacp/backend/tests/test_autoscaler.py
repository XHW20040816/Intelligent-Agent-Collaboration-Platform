"""扩缩容看门狗：队列深度评估、暂停/恢复动作与事件留痕。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.agent import Agent
from app.models.task import SubTask
from app.services import autoscaler

# 每个测试进程使用独立前缀，teardown 只删自己创建的行，避免污染开发库
# 里真实注册的 Agent。
SUFFIX = uuid.uuid4().hex[:8]


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_scale_agents():
    yield
    # 用独立引擎清理：全局连接池可能绑定到本测试已关闭的事件循环
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(
                delete(Agent).where(Agent.name.like(f"scale-{SUFFIX}-%"))
            )
            await session.commit()
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


def _mk_agent(status: str, minutes_ago: int = 0, idle_minutes_ago: int | None = None) -> Agent:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return Agent(
        name=f"scale-{SUFFIX}-{uuid.uuid4().hex[:8]}",
        type="code_agent",
        endpoint="http://localhost:9",
        status=status,
        # 心跳一直是新鲜的：正常 Agent 会持续续心跳，不能作为空闲判据
        last_heartbeat=now - timedelta(minutes=minutes_ago),
        last_task_finished_at=(
            None if idle_minutes_ago is None else now - timedelta(minutes=idle_minutes_ago)
        ),
        created_at=now - timedelta(days=1),
    )


async def _managed(agent_id: str) -> bool:
    """被测实例视为后端托管（可在缩容时被暂停、扩容时被恢复）。"""
    return True


async def _unmanaged(agent_id: str) -> bool:
    """静态拓扑实例（compose 固定拉起的 Agent 进程）。"""
    return False


@pytest.mark.asyncio
async def test_scale_up_recovers_paused(db, monkeypatch):
    monkeypatch.setattr(settings, "autoscaler_scale_up_threshold", 1)
    monkeypatch.setattr(autoscaler, "_is_managed", _managed)
    paused = _mk_agent("paused")
    db.add(paused)
    await db.commit()

    async def _deep(session):
        return 20

    monkeypatch.setattr(autoscaler, "queue_depth", _deep)
    result = await autoscaler.evaluate(db)
    assert result["queue_depth"] == 20
    assert any(a["action"] == "scale_up" for a in result["actions"])
    await db.refresh(paused)
    assert paused.status == "online"
    # 清理自建实例：残留的空闲 Agent 会抢占后续 scale_down 的 limit(1)
    await db.delete(paused)
    await db.commit()


@pytest.mark.asyncio
async def test_scale_down_pauses_idle(db, monkeypatch):
    monkeypatch.setattr(settings, "autoscaler_scale_down_threshold", 0)
    monkeypatch.setattr(settings, "autoscaler_idle_minutes", 30)
    monkeypatch.setattr(autoscaler, "_is_managed", _managed)
    # 心跳刚刚续过、但任务结束已超过阈值：这才是合法的"空闲"
    idle = _mk_agent("online", minutes_ago=0, idle_minutes_ago=30 * 24 * 60)
    db.add(idle)
    await db.commit()

    async def _empty(session):
        return 0

    monkeypatch.setattr(autoscaler, "queue_depth", _empty)
    result = await autoscaler.evaluate(db)
    assert any(a["action"] == "scale_down" for a in result["actions"])
    # 共享库可能有其他空闲实例：只校验本测试创建的这一个被暂停
    from sqlalchemy import select

    check = (
        await db.execute(select(Agent).where(Agent.name == idle.name))
    ).scalars().first()
    assert check.status == "paused"
    await db.delete(check)
    await db.commit()


@pytest.mark.asyncio
async def test_scale_down_skips_unmanaged_static_agents(db, monkeypatch):
    """静态拓扑（compose 固定拉起）的实例不归 autoscaler 管。

    把它标 paused 停不掉任何进程，只会让调度器跳过它，平台侧于是"一个 Agent
    都没有"：意图解析与任务分发同时失效。
    """
    monkeypatch.setattr(settings, "autoscaler_scale_down_threshold", 0)
    monkeypatch.setattr(settings, "autoscaler_idle_minutes", 30)
    monkeypatch.setattr(autoscaler, "_is_managed", _unmanaged)
    static = _mk_agent("online", minutes_ago=0, idle_minutes_ago=30 * 24 * 60)
    db.add(static)
    await db.commit()

    async def _empty(session):
        return 0

    monkeypatch.setattr(autoscaler, "queue_depth", _empty)
    result = await autoscaler.evaluate(db)
    assert not any(a["action"] == "scale_down" for a in result["actions"])
    await db.refresh(static)
    assert static.status == "online"
    await db.delete(static)
    await db.commit()


@pytest.mark.asyncio
async def test_scale_down_skips_recently_active_agent(db, monkeypatch):
    """回归：心跳新鲜且刚干完活的 Agent 不能被当成空闲暂停。"""
    monkeypatch.setattr(settings, "autoscaler_scale_down_threshold", 0)
    monkeypatch.setattr(settings, "autoscaler_idle_minutes", 30)
    monkeypatch.setattr(autoscaler, "_is_managed", _managed)
    active = _mk_agent("online", minutes_ago=0, idle_minutes_ago=5)
    db.add(active)
    await db.commit()

    async def _empty(session):
        return 0

    monkeypatch.setattr(autoscaler, "queue_depth", _empty)
    await autoscaler.evaluate(db)
    await db.refresh(active)
    assert active.status == "online"
    await db.delete(active)
    await db.commit()


@pytest.mark.asyncio
async def test_scale_down_never_run_agent_uses_created_at(db, monkeypatch):
    """从未跑过任务的实例以创建时间起算：刚上线不暂停，久置才暂停。"""
    monkeypatch.setattr(settings, "autoscaler_scale_down_threshold", 0)
    monkeypatch.setattr(settings, "autoscaler_idle_minutes", 30)
    monkeypatch.setattr(autoscaler, "_is_managed", _managed)
    fresh = _mk_agent("online", minutes_ago=0)
    fresh.created_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(fresh)
    await db.commit()

    async def _empty(session):
        return 0

    monkeypatch.setattr(autoscaler, "queue_depth", _empty)
    await autoscaler.evaluate(db)
    await db.refresh(fresh)
    assert fresh.status == "online"
    await db.delete(fresh)
    await db.commit()


@pytest.mark.asyncio
async def test_no_action_in_steady_state(db, monkeypatch):
    async def _mid(session):
        return 5

    monkeypatch.setattr(autoscaler, "queue_depth", _mid)
    result = await autoscaler.evaluate(db)
    assert result["actions"] == []


@pytest.mark.asyncio
async def test_queue_depth_counts_pending(db):
    """队列深度把 pending 子任务算进去。

    复用"库里已有的最新任务"，空库时静默跳过、非空时又会
    受别的用例数据影响。这里自己造一条任务与子任务，跑完删除。
    """
    from app.models.task import Task

    task = Task(
        id=f"t-{uuid.uuid4().hex[:8]}",
        intent_id=None,
        status="running",
        dag_definition={"nodes": [], "edges": []},
    )
    db.add(task)
    await db.commit()
    subtask = SubTask(
        task_id=task.id,
        node_id=f"depth-{uuid.uuid4().hex[:6]}",
        description="autoscaler depth probe",
        status="pending",
        dependencies=[],
        input_data={"agent_type": "code_agent"},
    )
    db.add(subtask)
    await db.commit()
    subs_id = subtask.id
    try:
        depth = await autoscaler.queue_depth(db)
        assert depth >= 1
    finally:
        # 探针子任务必须清理，否则会永久抬高后续用例的 queue_depth（进而误触缩容分支）
        await db.execute(delete(SubTask).where(SubTask.id == subs_id))
        await db.execute(delete(Task).where(Task.id == task.id))
        await db.commit()
