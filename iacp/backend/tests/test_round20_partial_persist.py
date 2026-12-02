"""第 20 轮：部分落盘（半成品项目）。

原语义：整任务成功才提交项目。第三个节点挂掉，前两个节点的代码一起丢，
用户白跑十几分钟，项目页什么也没有。

新语义（本测试锁定的行为）：
- 节点完成即落盘，项目状态为 building；
- 任务失败/取消时，已完成节点的产物保留，项目状态为 partial（半成品）；
- 任务全部完成且编译验证通过 → ready；编译不过 → broken；
- 每个项目目录下有 .iacp/manifest.json 说明"哪个节点写了哪些文件/为什么失败"。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'round20.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _subtask(task_id: str, node_id: str, status: str = "completed", files=None, **kw):
    payload = {
        "id": str(uuid.uuid4()),
        "task_id": task_id,
        "node_id": node_id,
        "description": f"节点{node_id}",
        "status": status,
        "input_data": {"files": list((files or {}).keys())},
        "output_data": (
            {"files": files, "language": "python"} if files is not None else None
        ),
        "created_at": _now(),
        "updated_at": _now(),
    }
    payload.update(kw)
    return SubTask(**payload)


GOOD_MODEL = "class User:\n    name: str = ''\n"
GOOD_MAIN = "from app.models.user import User\n\napp = User()\n"


async def _seed(tmp_path, monkeypatch, subtasks):
    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", status="running",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        for st in subtasks:
            s.add(st)
        await s.commit()
    return engine, Session


# ─── 1. 节点完成即落盘 ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_flush_writes_files_before_task_finishes(tmp_path, monkeypatch):
    """任务还在跑，已完成节点的文件就应该在磁盘上。"""
    sub = _subtask("t-1", "1", files={"app/models/user.py": GOOD_MODEL})
    engine, Session = await _seed(tmp_path, monkeypatch, [sub])

    async with Session() as s:
        task = await s.get(Task, "t-1")
        planned, _ = ee._collect_planned(
            (await s.execute(select(SubTask))).scalars().all()
        )
        await ee._persist_planned(s, task, planned, phase="node")

    project_dir = tmp_path / "projects" / "p-1"
    assert (project_dir / "app/models/user.py").read_text(encoding="utf-8") == GOOD_MODEL

    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "building"
        assert project.file_count == 1
    await engine.dispose()


# ─── 2. 任务失败：已完成产物保留，状态 partial ──────────────────────

@pytest.mark.asyncio
async def test_failed_task_keeps_completed_outputs(tmp_path, monkeypatch):
    done = _subtask("t-1", "1", files={"app/models/user.py": GOOD_MODEL})
    broken = _subtask(
        "t-1", "2", status="failed",
        error_message="Agent 超时: ReadTimeout",
    )
    engine, Session = await _seed(tmp_path, monkeypatch, [done, broken])

    async with Session() as s:
        task = await s.get(Task, "t-1")
        task.status = "failed"
        await s.commit()
        result = await ee._finalize_project(s, task, "failed")

    assert result["status"] == "partial"
    project_dir = tmp_path / "projects" / "p-1"
    # 关键：第一个节点的代码没有因为第二个节点失败而消失
    assert (project_dir / "app/models/user.py").is_file()

    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "partial"
        detail = project.status_detail or {}
        assert detail["outcome"] == "failed"
        assert detail["completed_nodes"] == 1
        assert detail["total_nodes"] == 2
        assert detail["failed_nodes"][0]["node"] == "2"
        assert "半成品" in detail["message"]

    manifest = json.loads((project_dir / ".iacp/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "partial"
    assert manifest["nodes"]["1"]["status"] == "completed"
    assert manifest["nodes"]["2"]["status"] == "failed"
    assert "ReadTimeout" in manifest["nodes"]["2"]["error"]
    await engine.dispose()


# ─── 3. 任务成功 + 编译通过 → ready ─────────────────────────────────

@pytest.mark.asyncio
async def test_completed_and_verified_marks_ready(tmp_path, monkeypatch):
    a = _subtask("t-1", "1", files={"app/models/user.py": GOOD_MODEL})
    b = _subtask("t-1", "2", files={"app/main.py": GOOD_MAIN})
    engine, Session = await _seed(tmp_path, monkeypatch, [a, b])

    async with Session() as s:
        task = await s.get(Task, "t-1")
        task.status = "completed"
        await s.commit()
        result = await ee._finalize_project(s, task, "completed")

    assert result["status"] == "ready"
    assert result["verify"]["ok"] is True
    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "ready"
        assert project.verify["ok"] is True
    await engine.dispose()


# ─── 4. 任务成功但编译不过 → broken（不再假装成功）──────────────────

@pytest.mark.asyncio
async def test_uncompilable_project_marked_broken(tmp_path, monkeypatch):
    a = _subtask("t-1", "1", files={"app/models/user.py": GOOD_MODEL})
    b = _subtask("t-1", "2", files={"app/main.py": "def broken(:\n    pass\n"})
    engine, Session = await _seed(tmp_path, monkeypatch, [a, b])

    async with Session() as s:
        task = await s.get(Task, "t-1")
        task.status = "completed"
        await s.commit()
        result = await ee._finalize_project(s, task, "completed")

    assert result["status"] == "broken"
    assert result["verify"]["ok"] is False
    # 能定位到是哪个节点/哪个文件编译不过，供自动修复回灌
    assert "2" in result["broken_nodes"]
    assert any("main.py" in p for p in result["broken_paths"])

    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "broken"
        assert project.verify["ok"] is False
    await engine.dispose()


# ─── 5. 没有产物时不乱建项目 ────────────────────────────────────────

@pytest.mark.asyncio
async def test_no_artifacts_keeps_project_untouched(tmp_path, monkeypatch):
    plan = _subtask("t-1", "1", status="completed")
    plan.output_data = {"plan": "先做模型层，再做接口层，最后写文档。"}
    engine, Session = await _seed(tmp_path, monkeypatch, [plan])

    async with Session() as s:
        task = await s.get(Task, "t-1")
        result = await ee._finalize_project(s, task, "completed")

    assert result["status"] == ""
    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status in (None, "ready")
        assert project.file_count == 0
    await engine.dispose()
