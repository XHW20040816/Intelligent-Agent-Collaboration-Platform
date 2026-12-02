"""第十四轮：证据入库不能阻塞任务推进。

问题：`_execute_subtask` 在把子任务置为 completed 之后，同步 `await ingest_evidence(...)`。
首次入库要加载 sentence-transformers：实测 import torch 约 15s + 模型加载约 9s
（模型未缓存时还要下载数百 MB），离线环境可能几分钟。这段时间里：

- 任务停在 running，但心跳仍在续期 → 看门狗不会回收，前端看起来彻底卡死；
- 每一层每个子任务都要付一次这个代价，多节点任务串行累加。

实测：节点 1 完成到节点 2 开始之间空转 18 秒；在 uvicorn 进程里（模型冷缓存）
空转超过 4 分钟仍未推进。

修复：证据入库改为后台任务（带强引用）+ 超时，索引慢/失败只记日志，任务照常推进。
"""
import asyncio
import inspect
import sys

import pytest

sys.path.insert(0, ".")


def test_evidence_index_is_not_awaited_inline():
    """回归守卫：completed 之后不能再同步 await 证据入库。"""
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._execute_subtask)
    assert "await ingest_evidence(" not in src
    assert "_schedule_evidence_index(" in src


def test_evidence_index_has_timeout_and_is_backgrounded():
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._schedule_evidence_index)
    # 必须真正起后台任务，而不是包一层 try 继续等
    assert "asyncio.create_task(" in src
    assert "asyncio.wait_for(" in src
    assert "TimeoutError" in src
    # 任务对象必须被强引用持有（事件循环只保留弱引用）
    assert "_evidence_tasks.add(task)" in src
    assert "add_done_callback" in src


@pytest.mark.asyncio
async def test_slow_index_does_not_block_or_raise(monkeypatch):
    """索引协程卡住时，调度函数必须立刻返回，且超时后不把异常抛给调用方。"""
    from app.core import execution_engine as ee

    async def _hang(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(ee, "ingest_evidence", _hang)
    monkeypatch.setattr(ee, "EVIDENCE_INDEX_TIMEOUT_SECONDS", 0.05)

    loop = asyncio.get_running_loop()
    start = loop.time()
    ee._schedule_evidence_index(
        agent_type="code_agent", description="d", output={}, task_id="t", owner_id="u"
    )
    assert loop.time() - start < 0.5, "调度必须立即返回"

    # 等超时触发并让 done 回调清理强引用
    await asyncio.sleep(0.2)
    assert not ee._evidence_tasks, "完成的任务必须从强引用集合中移除"


@pytest.mark.asyncio
async def test_index_exception_is_swallowed(monkeypatch):
    """索引抛异常不能影响任务状态。"""
    from app.core import execution_engine as ee

    async def _boom(*args, **kwargs):
        raise RuntimeError("chroma down")

    monkeypatch.setattr(ee, "ingest_evidence", _boom)

    ee._schedule_evidence_index(
        agent_type="code_agent", description="d", output={}, task_id="t", owner_id="u"
    )
    await asyncio.sleep(0.2)
    assert not ee._evidence_tasks


@pytest.mark.asyncio
async def test_index_still_runs_when_fast(monkeypatch):
    """正常路径：后台任务确实执行了索引（不能被超时逻辑吞掉）。"""
    from app.core import execution_engine as ee

    seen = {}

    async def _ok(agent_type, description, output, task_id, owner_id, node_id=""):
        seen.update(
            agent_type=agent_type,
            task_id=task_id,
            owner_id=owner_id,
            node_id=node_id,
        )
        return "doc-1"

    monkeypatch.setattr(ee, "ingest_evidence", _ok)

    ee._schedule_evidence_index(
        agent_type="test_agent", description="d", output={}, task_id="t-1",
        owner_id="u-1", node_id="node_2",
    )
    await asyncio.sleep(0.2)
    assert seen == {
        "agent_type": "test_agent",
        "task_id": "t-1",
        "owner_id": "u-1",
        "node_id": "node_2",
    }
