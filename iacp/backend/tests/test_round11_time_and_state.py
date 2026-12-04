"""第十一轮：时间序列化时区 + 中间态并发写入 + 后台任务生命周期。

1. 库里统一存 naive UTC，对外必须带 `+00:00` 偏移。否则前端 `new Date()`
   按本地时间解析，UTC+8 部署下全站时间早 8 小时。
2. 执行引擎推进中间态（verifying / healing）不能用无条件赋值：cancel 端点
   可能已把子任务置为 cancelled，覆盖后引擎只 publish 不落库，节点永久卡住。
3. asyncio 只保留任务的弱引用，后台执行任务必须被强引用持有。
"""
import inspect
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, ".")

from app.core.time_utils import iso_utc  # noqa: E402

# ─── 1. 时间序列化 ───────────────────────────────────────────────────

def test_iso_utc_marks_naive_datetime_as_utc():
    """naive 时间按库约定视为 UTC，输出必须带偏移量。"""
    assert iso_utc(datetime(2026, 12, 1, 5, 10, 1)) == "2026-12-01T05:10:01+00:00"


def test_iso_utc_converts_aware_datetime_to_utc():
    tz8 = timezone(timedelta(hours=8))
    assert iso_utc(datetime(2026, 12, 1, 13, 10, 1, tzinfo=tz8)) == (
        "2026-12-01T05:10:01+00:00"
    )


def test_iso_utc_passes_through_none():
    assert iso_utc(None) is None


def test_skill_response_serializes_with_offset():
    """Pydantic 的 datetime 字段默认也输出 naive 字符串，必须显式序列化。"""
    from app.schemas.skill import SkillConfigResponse

    model = SkillConfigResponse(
        id="s1",
        name="demo",
        display_name="演示",
        created_at=datetime(2026, 12, 1, 5, 10, 1),
        updated_at=datetime(2026, 12, 1, 6, 0, 0),
    )
    dumped = model.model_dump(mode="json")
    assert dumped["created_at"].endswith("+00:00"), dumped["created_at"]
    assert dumped["updated_at"].endswith("+00:00"), dumped["updated_at"]


def test_agent_response_serializes_with_offset():
    from app.schemas.agent import AgentResponse

    model = AgentResponse(
        id="a1",
        name="agent",
        type="code_agent",
        model="m",
        api_format="openai_chat",
        capabilities=[],
        description="",
        status="online",
        endpoint="http://127.0.0.1:9",
        registered_at=datetime(2026, 12, 1, 5, 10, 1),
        last_heartbeat=None,
    )
    dumped = model.model_dump(mode="json")
    assert dumped["registered_at"].endswith("+00:00")
    assert dumped["last_heartbeat"] is None


def test_no_naive_isoformat_left_in_api_layer():
    """回归守卫：接口层不允许再直接 isoformat() 输出 naive 时间。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for path in list((root / "api").rglob("*.py")) + list((root / "services").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if ".isoformat()" in text:
            for i, line in enumerate(text.splitlines(), 1):
                if ".isoformat()" in line:
                    offenders.append(f"{path.relative_to(root)}:{i}")
    assert not offenders, f"仍有无时区的 isoformat 输出: {offenders}"


# ─── 2. 中间态条件更新 ───────────────────────────────────────────────

def test_engine_does_not_assign_intermediate_state_directly():
    """verifying / healing 必须走条件更新，不能直接给 status 赋值后 commit。"""
    from app.core import execution_engine

    src = inspect.getsource(execution_engine._execute_subtask)
    assert 'subtask.status = "verifying"' not in src
    assert 'subtask.status = "healing"' not in src
    assert "_set_subtask_state(" in src


@pytest.mark.asyncio
async def test_intermediate_transition_respects_cancelled():
    """库里已是 cancelled 时，中间态推进必须失败，不能覆盖取消。"""
    import uuid

    from sqlalchemy import delete, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.config import settings
    from app.core.execution_engine import _set_subtask_state
    from app.models.task import SubTask, Task

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    task_id, st_running, st_cancelled = (
        f"r11-task-{suffix}", f"r11-run-{suffix}", f"r11-cancel-{suffix}",
    )
    try:
        async with factory() as db:
            db.add(Task(id=task_id, dag_definition={"nodes": [], "edges": []},
                        status="running"))
            await db.flush()
            db.add(SubTask(id=st_running, task_id=task_id, node_id="n1",
                           description="d", status="running"))
            db.add(SubTask(id=st_cancelled, task_id=task_id, node_id="n2",
                           description="d", status="cancelled"))
            await db.commit()

        async with factory() as db:
            assert await _set_subtask_state(db, st_running, ("running",), "verifying") is True
            # 已取消的不能被无条件覆盖
            assert await _set_subtask_state(
                db, st_cancelled, ("running", "healing"), "verifying"
            ) is False

        async with factory() as db:
            rows = (await db.execute(
                select(SubTask).where(SubTask.id.in_([st_running, st_cancelled]))
            )).scalars().all()
            by_id = {r.id: r.status for r in rows}
            assert by_id[st_running] == "verifying"
            assert by_id[st_cancelled] == "cancelled"

            await db.execute(delete(SubTask).where(SubTask.task_id == task_id))
            await db.execute(delete(Task).where(Task.id == task_id))
            await db.commit()
    finally:
        await engine.dispose()


# ─── 3. 后台任务生命周期 ─────────────────────────────────────────────

def test_background_execution_task_is_strongly_referenced():
    """事件循环只弱引用任务，必须自行持有，否则执行中途可能被 GC 掉。"""
    from app.core import execution_runner

    src = inspect.getsource(execution_runner.dispatch_background)
    assert "_background_tasks.add(bg_task)" in src
    assert "_background_tasks.discard(t)" in src


# ─── 4. 启动幂等：并发双击只允许一个请求成功 ─────────────────────────

def test_start_uses_atomic_conditional_update():
    """启动前必须做 pending → running 的原子认领，不能只靠读状态判断。"""
    from app.api.v1 import executions

    src = inspect.getsource(executions.start_execution)
    assert "TaskModel.status == \"pending\"" in src
    assert "rowcount" in src
    assert "409" in src


def test_engine_accepts_preclaimed_task():
    """入口已把状态改成 running，引擎不能再按"只有 pending 能启动"拒掉它。"""
    from app.core import execution_engine

    sig = inspect.signature(execution_engine.execute_task)
    assert "preclaimed" in sig.parameters
    src = inspect.getsource(execution_engine.execute_task)
    assert 'preclaimed and task.status == "running"' in src


@pytest.mark.asyncio
async def test_double_start_second_call_returns_409(monkeypatch):
    """模拟并发双击：第一次 200，第二次必须是 409 而不是"假成功"。"""
    import asyncio
    import uuid
    from types import SimpleNamespace

    from fastapi import HTTPException
    from sqlalchemy import delete, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.api.v1 import executions
    from app.config import settings
    from app.core import execution_router
    from app.models.task import Task

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    task_id, owner = f"r11-start-{suffix}", f"r11-owner-{suffix}"
    started: list[tuple[str, bool]] = []

    def fake_run(task_id_: str, preclaimed: bool = False):
        started.append((task_id_, preclaimed))

    monkeypatch.setattr(execution_router, "dispatch_background", fake_run)
    try:
        async with factory() as db:
            db.add(Task(id=task_id, owner_id=owner, dag_definition={}, status="pending"))
            await db.commit()

        request = SimpleNamespace(state=SimpleNamespace(user={"id": owner, "role": "user"}))

        async with factory() as db:
            first = await executions.start_execution(task_id, request, db)
            assert first["task_id"] == task_id
            assert first["status"] == "started"
            assert first["runtime_profile"] == "flash"
            assert first["execution_id"]
            await asyncio.sleep(0)
            # 后台任务拿到的是"已认领"标记，否则引擎会把 running 判为不可启动
            assert started == [(task_id, True)]

            with pytest.raises(HTTPException) as exc:
                await executions.start_execution(task_id, request, db)
            assert exc.value.status_code == 409

            status = (await db.execute(
                select(Task.status).where(Task.id == task_id)
            )).scalar_one()
            assert status == "running"
    finally:
        # 清理放在 finally：断言失败时也不能把脏数据留在库里
        try:
            async with factory() as db:
                await db.execute(delete(Task).where(Task.id == task_id))
                await db.commit()
        finally:
            await engine.dispose()
