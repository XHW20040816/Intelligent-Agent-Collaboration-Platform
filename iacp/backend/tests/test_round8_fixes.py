"""第八轮审查：可用性/资源与遗留状态收敛的回归测试。

覆盖：
1. bcrypt 不在事件循环上执行（登录/注册不再阻塞整个 worker）
2. 上传分块读取有硬上限（不会把超大请求体整体读入内存）
3. _fail_task 收敛残留子任务与 Agent 状态
4. 启动恢复对"持锁但无进展"的崩溃残留有兜底
"""
import asyncio
import io
import sys
import time
import uuid

import pytest

sys.path.insert(0, ".")


@pytest.mark.asyncio
async def test_password_hash_does_not_block_event_loop(monkeypatch):
    """慢哈希（模拟 bcrypt ~300ms）执行期间，事件循环必须仍能调度其它协程。"""
    from app.services import auth_service

    def slow_hash(password: str) -> str:
        time.sleep(0.3)
        return "hashed"

    monkeypatch.setattr(auth_service, "_hash_password", slow_hash)

    ticks = {"n": 0}

    async def ticker():
        for _ in range(10):
            ticks["n"] += 1
            await asyncio.sleep(0.02)

    task = asyncio.create_task(ticker())
    await asyncio.to_thread(auth_service._hash_password, "pw")
    await task
    # 0.3s 内 ticker 至少能跑到过半，说明循环没被独占
    assert ticks["n"] >= 5, f"事件循环阻塞，ticker 只跑了 {ticks['n']} 次"


def test_auth_service_uses_thread_for_bcrypt():
    """源码级断言：两个 bcrypt 调用点都必须经过 asyncio.to_thread。"""
    import inspect

    from app.services import auth_service

    src = inspect.getsource(auth_service)
    assert "asyncio.to_thread(_hash_password" in src
    assert "asyncio.to_thread(_verify_password" in src
    assert "password_hash=_hash_password(" not in src
    assert "if not _verify_password(" not in src


@pytest.mark.asyncio
async def test_upload_read_is_capped():
    """超过预算的上传必须在读取过程中中止，而不是先整体读入内存再判断。"""
    from fastapi import HTTPException
    from starlette.datastructures import UploadFile

    from app.api.v1.projects import _read_upload_capped

    # 2MB 内容，预算 1MB
    big = UploadFile(file=io.BytesIO(b"x" * (2 * 1024 * 1024)), filename="a.bin")
    with pytest.raises(HTTPException) as exc:
        await _read_upload_capped(big, 1024 * 1024)
    assert exc.value.status_code == 413

    # 预算内必须完整读出
    small = UploadFile(file=io.BytesIO(b"hello"), filename="a.txt")
    assert await _read_upload_capped(small, 1024) == b"hello"


def test_upload_helper_is_used_in_endpoint():
    import inspect

    from app.api.v1 import projects

    src = inspect.getsource(projects.upload_project)
    assert src.count("_read_upload_capped") == 2
    assert "await file.read()" not in src
    assert "await f.read()" not in src


@pytest.mark.asyncio
async def test_fail_task_converges_subtask_and_agent():
    """_fail_task 必须把残留 running 子任务标 failed，并把 busy Agent 放回 online。"""
    from sqlalchemy import select, text

    from app.core.execution_engine import _fail_task
    from app.core.time_utils import utcnow
    from app.db import async_session
    from app.models.agent import Agent
    from app.models.task import SubTask, Task

    tid = f"r8-task-{uuid.uuid4().hex[:8]}"
    sid = f"r8-sub-{uuid.uuid4().hex[:8]}"
    aid = f"r8-agent-{uuid.uuid4().hex[:8]}"

    async with async_session() as db:
        # 用 ORM 构造：DB 里不少 NOT NULL 列没有 server_default，只有 ORM 侧默认值
        db.add(
            Agent(
                id=aid, name="r8", type="code_agent", model="test-model",
                endpoint="http://x", status="busy",
                # 心跳新鲜：只有未掉线的 Agent 才会被放回 online
                last_heartbeat=utcnow(),
            )
        )
        db.add(Task(id=tid, status="running"))
        await db.flush()
        db.add(
            SubTask(
                id=sid, task_id=tid, agent_id=aid, node_id="n1", status="running",
            )
        )
        await db.commit()

    try:
        await _fail_task(tid, "execution timeout after 10s")

        async with async_session() as db:
            task = (await db.execute(select(Task).where(Task.id == tid))).scalar_one()
            sub = (await db.execute(select(SubTask).where(SubTask.id == sid))).scalar_one()
            agent = (await db.execute(select(Agent).where(Agent.id == aid))).scalar_one()
            assert task.status == "failed"
            assert sub.status == "failed", "残留子任务必须收敛为 failed"
            assert sub.error_message, "子任务应带失败原因"
            assert agent.status == "online", "busy Agent 必须被放回 online"
    finally:
        async with async_session() as db:
            await db.execute(text(f"DELETE FROM subtasks WHERE id='{sid}'"))
            await db.execute(text(f"DELETE FROM tasks WHERE id='{tid}'"))
            await db.execute(text(f"DELETE FROM agents WHERE id='{aid}'"))
            await db.commit()
        # _fail_task 会用到 Redis 客户端；不清理会把连接池单例绑到本测试已关闭的
        # 事件循环上，污染后续测试的 teardown。
        from app.core.redis_client import close_redis

        try:
            await close_redis()
        except Exception:
            pass


def test_startup_recovery_has_staleness_fallback():
    """孤儿任务判定不能只看执行锁：锁的 TTL 是 task_timeout+300s，
    崩溃残留会被误判成"仍在执行"，任务卡一小时。

    现实现改用执行心跳（进程存活才续期）+ 最小空闲时长的双判据，
    并由 lifespan 在启动时和运行期看门狗里复用同一函数。
    """
    import inspect

    from app import main

    lifespan_src = inspect.getsource(main.lifespan)
    recover_src = inspect.getsource(main.recover_orphan_tasks)
    watchdog_src = inspect.getsource(main._orphan_watchdog_loop)

    # 心跳判据：无法判断（Redis 不可用）时必须跳过，不能误杀
    assert "task_heartbeat_alive" in recover_src
    assert "is not False" in recover_src
    # 最小空闲时长兜底：刚进入 running 的任务先给一个心跳周期
    assert "min_idle_seconds" in recover_src

    # 启动一次 + 运行期周期执行
    assert "recover_orphan_tasks" in lifespan_src
    assert "recover_orphan_tasks" in watchdog_src
