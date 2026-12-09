"""意图五元组与项目级文件规划的契约测试。

锁定三类此前只存在于文档里的行为：
1. priority / acceptance 是 SubTask 的真实列，并随 DAG 传递；
2. 两个节点写同一文件时，收集阶段不再静默覆盖；
3. 冲突槽位保留首份内容仅用于诊断，落盘阶段会跳过并判 broken。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.core.execution_engine import _collect_planned
from app.core.task_orchestrator import build_dag
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def test_subtask_table_has_priority_and_acceptance_columns():
    columns = set(SubTask.__table__.c.keys())
    assert {"priority", "acceptance"} <= columns


def test_build_dag_preserves_priority_and_acceptance():
    dag = build_dag(
        [
            {
                "node_id": "1",
                "agent_type": "code_agent",
                "description": "写入口",
                "dependencies": [],
                "files": ["app/main.py"],
                "priority": 5,
                "acceptance": ["入口可启动"],
            }
        ]
    )
    node = dag.nodes[0]
    assert node.priority == 5
    assert node.acceptance == ["入口可启动"]
    assert node.files == ["app/main.py"]


def _subtask(node_id: str, content: str):
    return SimpleNamespace(
        id=f"st-{node_id}",
        node_id=node_id,
        status="completed",
        description=f"节点{node_id}",
        output_data={"files": {"app/main.py": content}, "language": "python"},
        input_data={"files": ["app/main.py"]},
    )


def test_collect_planned_marks_conflict_instead_of_overwriting():
    planned, _ = _collect_planned([
        _subtask("1", "FIRST = 1\n"),
        _subtask("2", "SECOND = 2\n"),
    ])
    slot = planned["app/main.py"]
    assert slot["conflict"] is True
    assert slot["conflict_nodes"] == ["1", "2"]
    # 首份内容只用于诊断；落盘阶段看到 conflict 会整体跳过该文件。
    assert slot["content"] == "FIRST = 1\n"


def test_collect_planned_merges_identical_content_without_conflict():
    planned, _ = _collect_planned([
        _subtask("1", "SAME = 1\n"),
        _subtask("2", "SAME = 1\n"),
    ])
    slot = planned["app/main.py"]
    assert not slot.get("conflict")
    assert slot["owners"] == ["1(节点1)", "2(节点2)"]


@pytest.mark.asyncio
async def test_persist_refuses_to_write_conflicting_file(tmp_path, monkeypatch):
    """落盘阶段发现冲突时拒绝写入，不再让后写者静默覆盖。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as session:
        session.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0))
        session.add(
            Intent(
                id="i-1",
                user_input="做一个用户服务",
                project_id="p-1",
                status="parsed",
                parsed={},
            )
        )
        session.add(
            Task(
                id="t-1",
                intent_id="i-1",
                status="running",
                dag_definition={"project": {}},
            )
        )
        await session.commit()

    planned = {
        "app/main.py": {
            "content": "FIRST = 1\n",
            "language": "python",
            "owners": ["1(节点1)", "2(节点2)"],
            "nodes": ["1", "2"],
            "conflict": True,
            "conflict_nodes": ["1", "2"],
        }
    }
    async with Session() as session:
        task = await session.get(Task, "t-1")
        out = await ee._persist_planned(session, task, planned, phase="final")

    assert out["skipped_conflicts"] == [
        {
            "path": "app/main.py",
            "owners": ["1(节点1)", "2(节点2)"],
            "nodes": ["1", "2"],
        }
    ]
    assert not (tmp_path / "projects" / "p-1" / "app" / "main.py").exists()
    await engine.dispose()


@pytest.mark.asyncio
async def test_incremental_flush_skips_shared_file(tmp_path, monkeypatch):
    """节点完成时的增量落盘不能写"还有别的节点声明"的文件。

    否则节点 B 的增量提交会立刻覆盖节点 A 刚写的内容，最终冲突检测
    虽然能看到，但磁盘上已经被改过一次。
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'flush.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr("app.db.async_session", lambda: Session())

    async with Session() as session:
        session.add(Project(id="p-2", name="demo", files=[], file_count=0, total_size=0))
        session.add(
            Intent(
                id="i-2",
                user_input="做一个用户服务",
                project_id="p-2",
                status="parsed",
                parsed={},
            )
        )
        session.add(
            Task(
                id="t-2",
                intent_id="i-2",
                status="running",
                dag_definition={
                    "project": {},
                    "nodes": [
                        {"node_id": "1", "files": ["app/main.py"]},
                        {"node_id": "2", "files": ["app/main.py"]},
                    ],
                },
            )
        )
        session.add(
            SubTask(
                id="st-2",
                task_id="t-2",
                node_id="1",
                description="写入口",
                status="completed",
                input_data={"files": ["app/main.py"]},
                output_data={"files": {"app/main.py": "FIRST = 1\n"}},
            )
        )
        await session.commit()

    captured: dict = {}

    async def fake_persist(db, task, planned, phase="node"):
        captured["planned"] = planned
        return {"skipped_conflicts": []}

    monkeypatch.setattr(ee, "_persist_planned", fake_persist)
    await ee._flush_subtask_output("t-2", "st-2")

    assert captured.get("planned") in (None, {})
    await engine.dispose()
