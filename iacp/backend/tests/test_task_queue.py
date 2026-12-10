"""任务持久化队列：原子创建、孤儿任务自动重投与重投上限。"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core.redis_client import clear_task_heartbeat, task_heartbeat_alive
from app.models.intent import Intent
from app.models.task import SubTask, Task
from app.services import task_service


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


def _parsed_two_nodes() -> dict:
    return {
        "subtasks": [
            {"node_id": "1", "agent_type": "code_agent", "description": "节点一", "dependencies": []},
            {"node_id": "2", "agent_type": "code_agent", "description": "节点二", "dependencies": ["1"]},
        ],
        "constraints": {"language": "python"},
    }


@pytest.mark.asyncio
async def test_task_and_subtasks_are_created_atomically(db, monkeypatch):
    """子任务创建中途失败时，不能留下没有子任务的空任务。"""
    intent = Intent(
        id=f"i-{uuid.uuid4().hex[:8]}",
        user_input="做一个用户服务",
        status="parsed",
        parsed=_parsed_two_nodes(),
    )
    db.add(intent)
    await db.commit()
    intent_id = intent.id  # rollback 会让 ORM 对象过期，先取出主键

    def _boom(*args, **kwargs):
        raise RuntimeError("模拟组队信封落库时崩溃")

    # 组队结果与 Task 同事务写入：信封落库失败必须把 Task 一起回滚
    monkeypatch.setattr(task_service, "persist_team_messages", _boom)
    with pytest.raises(RuntimeError):
        await task_service.create_task_from_intent(db, intent_id)

    # 请求异常后依赖注入会关闭会话 → 回滚；这里显式回滚模拟同一语义
    await db.rollback()

    left = (
        await db.execute(select(Task).where(Task.intent_id == intent_id))
    ).scalars().all()
    assert left == [], "中途异常不应留下半成品任务"

    await db.execute(delete(Intent).where(Intent.id == intent_id))
    await db.commit()


async def _redis_ready() -> bool:
    """探测 Redis 是否可用。

    先重建连接池：上一条用例结束时其事件循环已关闭，池里的连接绑在旧循环上，
    直接探测会抛异常并被误判成"Redis 不可用"（串行跑第一条过、第二条挂）。
    """
    from app.core.redis_client import close_redis

    await close_redis()
    return await task_heartbeat_alive(f"probe-{uuid.uuid4().hex}") is not None


async def _mk_running_task(db, attempts: int = 0) -> tuple[Task, list[SubTask]]:
    task = Task(
        id=f"t-{uuid.uuid4().hex[:8]}",
        intent_id=None,
        status="running",
        dag_definition={"nodes": [], "edges": []},
        dispatch_attempts=attempts,
        updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(task)
    done = SubTask(task_id=task.id, node_id="1", description="已完成", status="completed")
    todo = SubTask(task_id=task.id, node_id="2", description="未完成", status="running")
    db.add_all([done, todo])
    await db.commit()
    await clear_task_heartbeat(task.id)
    return task, [done, todo]


@pytest.mark.asyncio
async def test_orphan_task_is_requeued_not_failed(db, monkeypatch):
    """执行进程消失：任务应被重新投递（running→pending），而不是直接判失败。"""
    if not await _redis_ready():
        pytest.fail(
            "需要 Redis：孤儿任务重投依赖真实 KV 状态，静默跳过等于这条回归从未跑过；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )
    task, (done, todo) = await _mk_running_task(db)

    dispatched: list[str] = []
    monkeypatch.setattr(
        "app.core.execution_router.dispatch_background",
        lambda task_id, preclaimed=False: dispatched.append(task_id),
    )

    from app import main
    from app.main import recover_orphan_tasks

    # 用测试自身的引擎/循环，避免全局 engine 的连接在用例结束后才异步关闭
    # （Windows proactor 下会报 "'NoneType' object has no attribute 'send'"）
    monkeypatch.setattr(main, "async_session", async_sessionmaker(db.bind, expire_on_commit=False))

    n = await recover_orphan_tasks(min_idle_seconds=0)
    assert n >= 1
    assert task.id in dispatched

    refreshed = (
        await db.execute(
            select(Task).where(Task.id == task.id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed.status == "pending"
    assert refreshed.dispatch_attempts == 1

    subs = {
        st.node_id: st
        for st in (
            await db.execute(
                select(SubTask)
                .where(SubTask.task_id == task.id)
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
    }
    assert subs["1"].status == "completed"  # 已完成节点保留，等价续跑
    assert subs["2"].status == "pending"

    for st in subs.values():
        await db.delete(st)
    await db.delete(refreshed)
    await db.commit()


@pytest.mark.asyncio
async def test_orphan_task_fails_after_attempt_cap(db, monkeypatch):
    """重投次数达到上限：收敛为 failed，避免必崩任务无限重投。"""
    if not await _redis_ready():
        pytest.fail(
            "需要 Redis：孤儿任务重投依赖真实 KV 状态，静默跳过等于这条回归从未跑过；"
            "请启动 Redis 或设置 TEST_REDIS_URL",
            pytrace=False,
        )
    task, subs = await _mk_running_task(db, attempts=settings.orphan_requeue_max_attempts)

    dispatched: list[str] = []
    monkeypatch.setattr(
        "app.core.execution_router.dispatch_background",
        lambda task_id, preclaimed=False: dispatched.append(task_id),
    )

    from app import main
    from app.main import recover_orphan_tasks

    monkeypatch.setattr(main, "async_session", async_sessionmaker(db.bind, expire_on_commit=False))

    await recover_orphan_tasks(min_idle_seconds=0)
    assert dispatched == []

    refreshed = (
        await db.execute(
            select(Task).where(Task.id == task.id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed.status == "failed"

    rows = (
        await db.execute(
            select(SubTask)
            .where(SubTask.task_id == task.id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for st in rows:
        await db.delete(st)
    await db.delete(refreshed)
    await db.commit()
