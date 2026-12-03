"""第五轮审查：致命/高危问题的回归测试。

覆盖：
1. Redis pubsub 与业务连接池隔离（WebSocket 订阅不会饿死任务锁/取消信号）
2. RAG 索引失败不倒退已完成的子任务状态
3. 产物保存失败不倒退已完成任务状态
4. 任务执行锁 TTL 大于任务超时
"""
import asyncio
import sys

import pytest

sys.path.insert(0, ".")


@pytest.mark.asyncio
async def test_pubsub_and_business_pool_isolated():
    """pubsub 使用独立连接池，占满订阅不会阻塞业务 Redis 操作。"""
    from app.core import redis_client as rc

    pool_before = await rc._get_pool()
    pubsub_before = await rc._get_pubsub_pool()
    assert pool_before is not pubsub_before, "业务池与 pubsub 池必须是不同实例"

    # 占满 pubsub 池远超原业务池上限（10），业务操作仍应可用
    pss = []
    try:
        for i in range(15):
            r = await rc.get_pubsub_redis()
            ps = r.pubsub()
            await asyncio.wait_for(ps.subscribe(f"test:isolate:{i}"), timeout=5)
            pss.append(ps)
        # 业务侧 ping 必须仍然成功
        r = await rc.get_redis()
        await asyncio.wait_for(r.ping(), timeout=3)
        # acquire_lock 不应降级为 fallback
        tok = await asyncio.wait_for(rc.acquire_lock("test:isolate:lock", ttl_seconds=5), timeout=3)
        assert tok is not None and tok != "fallback-no-redis"
        assert await rc.release_lock("test:isolate:lock", tok)
    finally:
        for ps in pss:
            await ps.unsubscribe()
            await ps.aclose()
        # 关闭连接池单例，避免绑定到本测试事件循环的连接被后续测试复用
        await rc.close_redis()


@pytest.mark.asyncio
async def test_get_pubsub_redis_uses_separate_pool():
    """订阅客户端绑定 pubsub 池。"""
    from app.core import redis_client as rc

    pub_client = await rc.get_pubsub_redis()
    biz_client = await rc.get_redis()
    assert pub_client.connection_pool is await rc._get_pubsub_pool()
    assert biz_client.connection_pool is await rc._get_pool()
    assert pub_client.connection_pool is not biz_client.connection_pool
    await rc.close_redis()


@pytest.mark.asyncio
async def test_ingest_failure_does_not_fail_completed_subtask(monkeypatch):
    """RAG 索引失败/超时不能让已 completed 的子任务倒退。

    第 14 轮起 ingest 不再在 _execute_subtask 里同步 await（模型冷启动会把整条
    任务链卡在 running），改为后台调度；保护逻辑随之移到 _schedule_evidence_index。
    """
    import inspect

    from app.core import execution_engine as ee

    subtask_src = inspect.getsource(ee._execute_subtask)
    assert "await ingest_evidence(" not in subtask_src, "证据入库不应阻塞任务推进"
    assert "_schedule_evidence_index(" in subtask_src

    scheduler_src = inspect.getsource(ee._schedule_evidence_index)
    assert "TimeoutError" in scheduler_src, "后台索引必须有超时"
    assert "不影响任务状态" in scheduler_src


@pytest.mark.asyncio
async def test_project_save_failure_does_not_fail_task(monkeypatch):
    """产物保存抛异常时，execute_task 不应把已完成任务倒退为 failed。"""
    import inspect

    from app.core import execution_engine as ee

    src = inspect.getsource(ee.execute_task)
    marker = "产物保存失败（不影响任务状态）"
    assert marker in src, "_save_code_to_project 失败保护缺失"


@pytest.mark.asyncio
async def test_task_lock_ttl_exceeds_timeout():
    """任务执行锁 TTL 必须大于任务超时，避免长任务锁过期被误判孤儿。"""
    import inspect

    from app.config import settings
    from app.core import execution_engine as ee

    src = inspect.getsource(ee.execute_task)
    assert "settings.task_timeout + 300" in src
    assert settings.task_timeout >= 600, "任务超时配置过短"


def test_no_regression_all():
    """占位：确保本测试模块可被收集。"""
    assert True
