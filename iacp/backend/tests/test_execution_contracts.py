from types import SimpleNamespace

import pytest

from app.core.execution_engine import _build_context, _parse_output, execute_task
from app.models.task import SubTask, Task


def test_build_context_includes_multifile_outputs():
    code_node = SimpleNamespace(
        description="生成项目",
        output_data={
            "files": {
                "src/main.py": "print('main')" * 10,
                "src/util.py": "def helper():\n    return True\n" * 10,
                "_language": "python",
            },
            "language": "python",
        },
    )
    test_node = SimpleNamespace(dependencies=["1"])

    context = _build_context(test_node, {"1": code_node})

    # 项目级上下文：路径出现在 `=== path ===` 段落头里，小文件给全文
    assert "src/main.py" in context
    assert "src/util.py" in context
    assert "print('main')" in context
    assert "_language" not in context


@pytest.mark.parametrize("marker_inside", [False, True])
def test_backend_parser_accepts_prompt_file_markers(marker_inside):
    marker = "### file: src/main.py"
    code = "print('hello')"
    raw = (
        f"```python\n{marker}\n{code}\n```"
        if marker_inside
        else f"{marker}\n```python\n{code}\n```"
    )

    result = _parse_output(raw, "code_agent")

    assert result["files"]["src/main.py"] == code
    assert "code_1.py" not in result["files"]


def test_agent_parser_accepts_prompt_file_markers():
    import importlib.util
    from pathlib import Path

    agent_server_path = (
        Path(__file__).resolve().parents[2]
        / "agents"
        / "shared"
        / "agent_server.py"
    )
    spec = importlib.util.spec_from_file_location("agent_server_test", agent_server_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    raw = "### file: src/main.py\n```python\nprint('hello')\n```"
    result = module._parse_output(raw, "code_agent")

    assert result["files"]["src/main.py"] == "print('hello')"
    assert "code_1.py" not in result["files"]


@pytest.mark.asyncio
async def test_cancellation_during_level_takes_priority_over_failure(monkeypatch):
    task = SimpleNamespace(
        id="task-1",
        status="pending",
        dag_definition={
            "nodes": [{
                "node_id": "1",
                "agent_type": "code_agent",
                "description": "generate code",
                "dependencies": [],
            }],
            "edges": [],
        },
    )
    subtask = SimpleNamespace(
        id="subtask-1",
        task_id="task-1",
        node_id="1",
        status="pending",
        dependencies=[],
        output_data={},
    )

    class Result:
        def __init__(self, items):
            self.items = items

        def scalars(self):
            return self

        def all(self):
            return self.items

        def scalar_one_or_none(self):
            return self.items[0] if self.items else None

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, statement):
            entity = statement.column_descriptions[0]["entity"]
            return Result([task] if entity is Task else [subtask])

        async def commit(self):
            return None

        async def refresh(self, instance):
            return None

    async def acquire_lock(*args, **kwargs):
        return "lock-token"

    async def release_lock(*args, **kwargs):
        return None

    async def publish_task_status(*args, **kwargs):
        return None

    async def publish_subtask_status(*args, **kwargs):
        return None

    async def check_cancellation(*args, **kwargs):
        return False

    async def clear_cancellation(*args, **kwargs):
        return None

    async def execute_isolated(task_id, subtask_id, owner_id=""):
        subtask.status = "failed"
        task.status = "cancelled"

    monkeypatch.setattr("app.api.deps.async_session", Session)
    monkeypatch.setattr("app.core.execution_engine.acquire_lock", acquire_lock)
    monkeypatch.setattr("app.core.execution_engine.release_lock", release_lock)
    monkeypatch.setattr("app.core.execution_engine.publish_task_status", publish_task_status)
    monkeypatch.setattr("app.core.execution_engine.publish_subtask_status", publish_subtask_status)
    monkeypatch.setattr("app.core.execution_engine.check_cancellation", check_cancellation)
    monkeypatch.setattr("app.core.execution_engine.clear_cancellation", clear_cancellation)
    monkeypatch.setattr("app.core.execution_engine._execute_subtask_isolated", execute_isolated)

    result = await execute_task("task-1")

    assert result == {"status": "cancelled"}
    assert task.status == "cancelled"
