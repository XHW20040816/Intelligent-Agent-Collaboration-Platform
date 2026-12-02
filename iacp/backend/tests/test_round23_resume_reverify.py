"""第 23 轮：超时收敛 + 闸门槽位泄漏 + 续跑 + 手动重新验证。

四个问题都是"看起来能用、真出事时救不回来"的类型：

1. 执行超时（wait_for 取消 execute_task）时，finally 里 task.status 还是 running，
   旧逻辑按状态判断直接跳过项目收敛 → 项目永远停在 building，用户看到"生成中"
   却再也等不到结论。
2. LocalGate 用 wait_for(shield(sem.acquire())) 排队：超时后 pending 仍可能拿到
   槽位，旧代码只在 finally 里"没完成就 cancel"，取消与唤醒竞争时槽位悄悄漏掉，
   每漏一次少一个名额，最终全部任务排队超时，只能重启。
3. 半成品没有续跑入口：要么手动改，要么整任务重跑（已完成节点白跑一遍）。
4. 手动改完文件后 project.verify 还是旧的，唯一的刷新办法是重跑整个任务。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path, name="round23.db"):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _req(user=None):
    return SimpleNamespace(
        state=SimpleNamespace(user=user or {"id": "u-1", "role": "admin", "username": "t"})
    )


# ─── 1. 超时/中止也要收敛项目 ────────────────────────────────────────

@pytest.mark.asyncio
async def test_aborted_task_settles_project_to_partial(tmp_path, monkeypatch):
    """任务卡在 running（被 wait_for 取消）时，已完成节点必须固化成 partial。"""
    from app.api import deps

    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(deps, "async_session", Session)

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        # 关键：任务状态仍是 running —— 这正是超时那一刻的真实状态
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="running",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="模型层",
                      status="completed", input_data={"files": ["app/models/user.py"]},
                      output_data={"files": {"app/models/user.py": "class User:\n    name: str = ''\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s2", task_id="t-1", node_id="2", description="接口层",
                      status="running", input_data={}, output_data=None,
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    result = await ee._settle_aborted_project("t-1")

    assert result["status"] == "partial"
    project_dir = tmp_path / "projects" / "p-1"
    assert (project_dir / "app/models/user.py").is_file()

    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "partial"
        assert project.status_detail["outcome"] == "failed"
        # 卡在 running 的节点必须被收敛掉，否则 manifest 里会写"永远在执行"
        node2 = (await s.execute(select(SubTask).where(SubTask.id == "s2"))).scalar_one()
        assert node2.status == "failed"
        assert "中止" in (node2.error_message or "")
    await engine.dispose()


@pytest.mark.asyncio
async def test_aborted_task_without_any_output_leaves_project_alone(tmp_path, monkeypatch):
    """一个节点都没完成时不该造出一个空的"半成品"。"""
    from app.api import deps

    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(deps, "async_session", Session)

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="running",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="唯一节点",
                      status="running", input_data={}, output_data=None,
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    assert await ee._settle_aborted_project("t-1") == {}
    async with Session() as s:
        project = await s.get(Project, "p-1")
        assert project.status == "building"  # 没产物可保，保持原状交给上层状态机
        assert project.file_count == 0
    await engine.dispose()


# ─── 2. 闸门槽位不泄漏 ──────────────────────────────────────────────

class _RaceSem:
    """假信号量：acquire 挂起，由测试决定何时"发放"槽位。"""

    def __init__(self):
        self.held = 0          # 已发放但未 release 的槽位
        self._waiters = []

    async def acquire(self):
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        await fut
        self.held += 1
        return True

    def release(self):
        self.held -= 1

    def grant(self):
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)

    def cancel_all(self):
        for fut in self._waiters:
            if not fut.done():
                fut.cancel()


@pytest.mark.asyncio
async def test_gate_does_not_leak_slot_when_granted_at_deadline(monkeypatch):
    """槽位恰好在排队超时那一刻到手：要么算"拿到"，要么还回去，不能凭空消失。

    复现路径：wait_for 超时 → on_wait（这里是最后一个 await）期间槽位到手 →
    下一轮 remaining<=0 → 抛 ConcurrencyWaitTimeout → 旧代码 finally 看到
    pending.done() 就跳过 cancel，于是 sem 少了一个名额，永远不会还。
    """
    from app.core.concurrency import LocalGate

    gate = LocalGate("race", 1)
    sem = _RaceSem()
    # 直接换上假信号量：release() 走的是 self._sem，只 patch _semaphore 会测不到释放
    gate._sem = sem
    gate._loop = asyncio.get_running_loop()

    async def on_wait():
        sem.grant()

    error = None
    try:
        await gate.acquire(timeout=0.05, on_wait=on_wait, tick=0.05)
    except Exception as exc:  # 超时也可以，但不能泄漏
        error = exc

    if error is None:
        # 拿到的槽位必须计入 in_flight，且能被正常释放
        assert gate.in_flight == 1
        gate.release()
    assert gate.in_flight == 0
    assert sem.held == 0
    assert gate.available == 1


@pytest.mark.asyncio
async def test_gate_releases_slot_when_waiter_cancelled(monkeypatch):
    """排队者被取消时同样不能把槽位带走（例如任务被 kill）。"""
    from app.core.concurrency import LocalGate

    gate = LocalGate("cancel", 1)
    sem = _RaceSem()
    gate._sem = sem
    gate._loop = asyncio.get_running_loop()

    async def waiter():
        await gate.acquire(timeout=5)

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate.waiting == 0
    assert sem.held == 0


# ─── 3. 续跑 ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_resume_resets_only_unfinished_nodes(tmp_path, monkeypatch):
    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "resume.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    started = []

    async def fake_run(task_id, preclaimed=False):
        started.append(task_id)

    cleared = []

    async def fake_clear(task_id):
        cleared.append(task_id)

    monkeypatch.setattr(ex, "_run_execution_with_timeout", fake_run)
    monkeypatch.setattr(ex, "clear_cancellation", fake_clear)

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="partial"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="failed",
                   dag_definition={"nodes": [], "edges": []},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="模型层",
                      status="completed", input_data={},
                      output_data={"files": {"app/models/user.py": "class User:\n    pass\n"}},
                      created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s2", task_id="t-1", node_id="2", description="接口层",
                      status="failed", input_data={"_repair_hint": "旧的编译错误"},
                      output_data=None, error_message="ReadTimeout",
                      created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s3", task_id="t-1", node_id="3", description="文档",
                      status="cancelled", input_data={}, output_data=None,
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        res = await ex.resume_execution("t-1", _req(), s)

    assert res["status"] == "resumed"
    assert set(res["resumed_nodes"]) == {"2", "3"}
    assert res["kept_nodes"] == ["1"]
    assert started == ["t-1"] and cleared == ["t-1"]

    await asyncio.sleep(0)  # 让 create_task 的调度完成
    async with Session() as s:
        task = await s.get(Task, "t-1")
        assert task.status == "pending"
        nodes = {st.node_id: st for st in (await s.execute(select(SubTask))).scalars().all()}
        # 已完成的节点原样保留：续跑的价值就在于不重跑它
        assert nodes["1"].status == "completed"
        assert nodes["1"].output_data["files"]
        assert nodes["2"].status == "pending"
        assert nodes["2"].output_data is None
        assert nodes["2"].error_message is None
        assert "_repair_hint" not in (nodes["2"].input_data or {})
        assert nodes["3"].status == "pending"
    await engine.dispose()


@pytest.mark.asyncio
async def test_resume_rejects_completed_task(tmp_path):
    """第 24 轮起 completed 也能续跑，但仅限"项目编译未通过"。

    这个用例覆盖的是没有项目（或项目健康）的 completed 任务：仍然必须拒绝，
    否则用户会对着一个已经跑完的任务反复点续跑。
    """
    from fastapi import HTTPException
    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "resume2.db")
    async with Session() as s:
        s.add(Intent(id="i-1", user_input="x", owner_id="u-1", status="parsed",
                     parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        with pytest.raises(HTTPException) as err:
            await ex.resume_execution("t-1", _req(), s)
    assert err.value.status_code == 400
    await engine.dispose()


@pytest.mark.asyncio
async def test_resume_is_owner_scoped(tmp_path):
    """别人的任务不能续跑（续跑等于让服务器花这个人的钱跑生成）。"""
    from fastapi import HTTPException
    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "resume3.db")
    async with Session() as s:
        s.add(Intent(id="i-1", user_input="x", owner_id="other", status="parsed",
                     parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="other", status="failed",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        with pytest.raises(HTTPException) as err:
            await ex.resume_execution("t-1", _req({"id": "u-1", "role": "user"}), s)
    assert err.value.status_code == 404
    await engine.dispose()


# ─── 4. 手动重新验证 ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reverify_picks_up_manual_fix(tmp_path, monkeypatch):
    """用户手改好后点"重新验证"，状态要从 broken 变成 ready。"""
    from app.api.v1 import projects as pj

    engine, Session = await _session(tmp_path, "verify.db")
    project_dir = tmp_path / "projects" / "p-1"
    (project_dir / "app").mkdir(parents=True)
    (project_dir / "app" / "main.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(pj, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", owner_id="u-1", status="broken",
                      files=[{"path": "app/main.py", "size": 20}], file_count=1, total_size=20,
                      status_detail={"outcome": "completed", "completed_nodes": 1,
                                     "total_nodes": 1, "message": "编译未通过"}))
        s.add(Intent(id="i-1", user_input="x", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        resp = await pj.verify_project_endpoint("p-1", _req(), s)
        assert resp["status"] == "broken"
        assert "未通过" in resp["status_detail"]["message"]

    # 用户把语法错误改好
    (project_dir / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")

    async with Session() as s:
        resp = await pj.verify_project_endpoint("p-1", _req(), s)
        assert resp["status"] == "ready"
        assert resp["verify"]["ok"] is True
        assert resp["status_detail"]["verified_at"]
        project = await s.get(Project, "p-1")
        assert project.status == "ready"
    await engine.dispose()


@pytest.mark.asyncio
async def test_reverify_keeps_partial_but_reports_compilable(tmp_path, monkeypatch):
    """半成品手改后验证通过：不能直接升成 ready（节点本来就没跑全）。"""
    from app.api.v1 import projects as pj

    engine, Session = await _session(tmp_path, "verify2.db")
    project_dir = tmp_path / "projects" / "p-1"
    (project_dir / "app").mkdir(parents=True)
    (project_dir / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")
    monkeypatch.setattr(pj, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", owner_id="u-1", status="partial",
                      files=[], file_count=0, total_size=0,
                      status_detail={"outcome": "failed", "completed_nodes": 1,
                                     "total_nodes": 3, "message": "半成品"}))
        await s.commit()

    async with Session() as s:
        resp = await pj.verify_project_endpoint("p-1", _req(), s)
    assert resp["status"] == "partial"
    assert "1/3" in resp["status_detail"]["message"]
    assert resp["verify"]["ok"] is True
    await engine.dispose()


# ─── 5. 历史坏文件不再"修不好也说不清" ─────────────────────────────

@pytest.mark.asyncio
async def test_legacy_broken_file_is_reported_separately(tmp_path, monkeypatch):
    """上一轮留下的坏文件会让项目一直 broken，但修复轮只重跑本次任务的节点。

    这种情况必须单独标出来，否则用户看到"编译未通过"却永远修不好，也不知道
    该动哪个文件。
    """
    engine, Session = await _session(tmp_path, "legacy.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    legacy_dir = tmp_path / "projects" / "p-1" / "legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "old.py").write_text("// 早期实验留下的 Java 注释\n", encoding="utf-8")

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="running",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="入口",
                      status="completed", input_data={"files": ["app/main.py"]},
                      output_data={"files": {"app/main.py": "app = object()\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        task.status = "completed"
        await s.commit()
        res = await ee._finalize_project(s, task, "completed")

    assert res["status"] == "broken"
    # 本次任务的节点没有写出坏文件 → 没有可回灌修复的节点
    assert res["broken_nodes"] == []
    assert res["legacy_broken"] == ["legacy/old.py"]

    async with Session() as s:
        project = await s.get(Project, "p-1")
        detail = project.status_detail
        assert detail["legacy_broken_files"] == ["legacy/old.py"]
        assert "历史文件" in detail["message"]
        assert "legacy/old.py" in detail["message"]
    await engine.dispose()


# ─── 5. 历史坏文件不再"修不好也说不清" ─────────────────────────────

@pytest.mark.asyncio
async def test_legacy_broken_file_is_reported_separately(tmp_path, monkeypatch):
    """上一轮留下的坏文件会让项目一直 broken，但修复轮只重跑本次任务的节点。

    这种情况必须单独标出来，否则用户看到"编译未通过"却永远修不好，也不知道
    该动哪个文件。
    """
    engine, Session = await _session(tmp_path, "legacy.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    legacy_dir = tmp_path / "projects" / "p-1" / "legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "old.py").write_text("// 早期实验留下的 Java 注释\n", encoding="utf-8")

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="running",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="入口",
                      status="completed", input_data={"files": ["app/main.py"]},
                      output_data={"files": {"app/main.py": "app = object()\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        task.status = "completed"
        await s.commit()
        res = await ee._finalize_project(s, task, "completed")

    assert res["status"] == "broken"
    # 本次任务的节点没有写出坏文件 → 没有可回灌修复的节点
    assert res["broken_nodes"] == []
    assert res["legacy_broken"] == ["legacy/old.py"]

    async with Session() as s:
        project = await s.get(Project, "p-1")
        detail = project.status_detail
        assert detail["legacy_broken_files"] == ["legacy/old.py"]
        assert "历史文件" in detail["message"]
        assert "legacy/old.py" in detail["message"]
    await engine.dispose()
