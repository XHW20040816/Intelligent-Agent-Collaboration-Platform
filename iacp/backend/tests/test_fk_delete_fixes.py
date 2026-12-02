"""第七轮：外键约束导致的删除失败问题回归测试。

1. delete_intent：subtasks.task_id → tasks.id 有外键，必须自底向上删除
   （先 SubTask/Message，再 Task），且用条件 DELETE 兜底 running 竞态。
2. delete_project：intents.project_id → projects.id 有外键，删项目前须先解绑 intent。
"""
import sys

import pytest

sys.path.insert(0, ".")


def test_delete_intent_order_subtask_before_task():
    """delete_intent 必须先删 SubTask 再删 Task（外键约束）。"""
    import inspect
    from app.api.v1 import intents

    src = inspect.getsource(intents.delete_intent)
    sub_del = src.index("delete(SubTask)")
    task_del = src.index("delete(Task)")
    assert sub_del < task_del, "删除顺序错误：须先删 SubTask 再删 Task（外键约束）"


def test_delete_intent_keeps_conditional_delete():
    """running 竞态的条件 DELETE 兜底仍在。"""
    import inspect
    from app.api.v1 import intents

    src = inspect.getsource(intents.delete_intent)
    assert "Task.status != \"running\"" in src or "Task.status!='running'" in src
    assert "rowcount" in src


def test_delete_project_unbinds_intents():
    """delete_project 须先把关联 intent 的 project_id 置 NULL。"""
    import inspect
    from app.api.v1 import projects

    src = inspect.getsource(projects.delete_project)
    assert "Intent.project_id" in src, "未解绑关联意图（外键约束会导致删除失败）"
    unbind = src.index("Intent.project_id")
    proj_del = src.index("db.delete(project)")
    assert unbind < proj_del, "须先解绑 intent 再删 project"


def test_projects_imports_intent_and_update():
    """确认所需导入齐全。"""
    from app.api.v1 import projects

    assert hasattr(projects, "Intent")
    assert hasattr(projects, "update")
