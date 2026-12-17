"""第六轮：两个低危观察项的回归测试。

1. 取消任务后 Agent 不残留 busy：
   - cancel 端点条件更新恢复 busy→online
   - 执行引擎三条提前退出分支调用 _release_busy_agent
2. 删除项目先删 DB 后清磁盘，且用 to_thread 异步清理
"""
import sys

sys.path.insert(0, ".")


def test_cancel_endpoint_restores_agent_status():
    """cancel_execution 按心跳新鲜度恢复 Agent：新鲜回 online，过期置 offline。"""
    import inspect

    from app.api.v1 import executions

    src = inspect.getsource(executions.cancel_execution)
    assert "agent_ids" in src, "未收集被取消子任务占用的 Agent"
    assert "Agent.status == \"busy\"" in src or "Agent.status=='busy'" in src, \
        "未做条件更新（应只恢复 busy 的 Agent）"
    # 无条件置 online 会让"已无心跳"的 Agent 短暂显示在线；现在统一走
    # heartbeat_status_case（心跳新鲜才 online，否则 offline）。
    assert "heartbeat_status_case" in src, "未按心跳新鲜度判定在线状态"


def test_cancel_endpoint_imports_update_and_agent():
    """确认所需导入齐全，避免 NameError。"""
    from app.api.v1 import executions

    assert hasattr(executions, "update")
    assert hasattr(executions, "Agent")


def test_execution_engine_early_returns_release_agent():
    """执行引擎中 3 条 busy 后的提前退出分支都恢复 Agent。"""
    import inspect

    from app.core import execution_engine as ee

    src = inspect.getsource(ee._execute_subtask)
    assert "async def _release_busy_agent" in src, "缺少恢复 Agent 的辅助函数"
    # 三条分支：自愈后取消、索引前取消、_finish_subtask 被取消拦截
    assert src.count("await _release_busy_agent()") >= 3, \
        "提前退出分支恢复调用不足 3 处"


def test_delete_project_db_before_disk():
    """删除项目：DB 提交在磁盘清理之前，且用 to_thread。"""
    import inspect

    from app.api.v1 import projects

    src = inspect.getsource(projects.delete_project)
    db_del = src.index("db.delete(project)")
    db_commit = src.index("db.commit()", db_del)
    disk_del = src.index("shutil.rmtree", db_commit)
    assert db_del < db_commit < disk_del, "顺序错误：须先删库提交，再清磁盘"
    assert "asyncio.to_thread(shutil.rmtree" in src, "磁盘清理未用 to_thread"
    assert "logger.warning" in src, "磁盘清理失败应有日志"
