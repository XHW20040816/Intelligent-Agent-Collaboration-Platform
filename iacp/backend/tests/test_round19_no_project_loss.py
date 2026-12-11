"""第 19 轮：不关联项目时的产物丢失 / 意图解析长期占用数据库连接。

这一轮查的是"主流程能不能把东西交付出去"：
前端"选择关联项目"是可选项，用户最自然的操作就是直接输入需求提交。
此时 intent.project_id 为 None，落盘函数此前直接 return —— 任务显示"已完成"，
但代码既没落盘也没有任何项目能看到。另外意图解析是同步接口，读事务跨越
整段 LLM 调用会让连接一直被占用。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.core.project_files import _auto_project_name
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _make_session(tmp_path):
    db_path = tmp_path / "round19.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _code_subtask(task_id: str, node_id: str = "1", **overrides):
    payload = {
        "id": str(uuid.uuid4()),
        "task_id": task_id,
        "node_id": node_id,
        "description": "模型层",
        "status": "completed",
        "input_data": {},
        "output_data": {
            "files": {"app/models/user.py": "class User:\n    pass\n"},
            "language": "python",
        },
        "created_at": _now(),
        "updated_at": _now(),
    }
    payload.update(overrides)
    return SubTask(**payload)


# ─── 1. 没有关联项目 → 自动建项目，产物不再丢失 ──────────────────────

@pytest.mark.asyncio
async def test_autocreates_project_when_intent_has_none(tmp_path, monkeypatch):
    engine, Session = await _make_session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        intent = Intent(id="i-1", user_input="做一个用户服务，包含登录和注册",
                        status="parsed", owner_id="u-1", project_id=None,
                        created_at=_now(), updated_at=_now())
        task = Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                    created_at=_now(), updated_at=_now())
        s.add_all([intent, task, _code_subtask("t-1")])
        await s.commit()

        await ee._save_code_to_project(s, await s.get(Task, "t-1"))

    async with Session() as s:
        projects = (await s.execute(select(Project))).scalars().all()
        refreshed_intent = await s.get(Intent, "i-1")

    assert len(projects) == 1
    project = projects[0]
    # 归属必须跟着意图走，否则自动建出来的项目普通用户看不见
    assert project.owner_id == "u-1"
    assert project.file_count == 1
    assert refreshed_intent.project_id == project.id
    assert (tmp_path / "projects" / project.id / "app/models/user.py").is_file()
    await engine.dispose()


# ─── 2. 没有任何产物 → 不建空项目 ────────────────────────────────────

@pytest.mark.asyncio
async def test_no_project_created_without_code_artifacts(tmp_path, monkeypatch):
    engine, Session = await _make_session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        intent = Intent(id="i-2", user_input="给我出个方案", status="parsed",
                        owner_id="u-1", project_id=None,
                        created_at=_now(), updated_at=_now())
        task = Task(id="t-2", intent_id="i-2", owner_id="u-1", status="completed",
                    created_at=_now(), updated_at=_now())
        plan = SubTask(id=str(uuid.uuid4()), task_id="t-2", node_id="1",
                       description="方案", status="completed", input_data={},
                       output_data={"plan": "1. 先建表\n2. 再写接口"},
                       created_at=_now(), updated_at=_now())
        s.add_all([intent, task, plan])
        await s.commit()

        await ee._save_code_to_project(s, await s.get(Task, "t-2"))

    async with Session() as s:
        count = (await s.execute(select(func.count()).select_from(Project))).scalar()
        refreshed = await s.get(Intent, "i-2")
    assert count == 0
    assert refreshed.project_id is None
    await engine.dispose()


# ─── 3. 已关联项目 → 复用，不重复建 ──────────────────────────────────

@pytest.mark.asyncio
async def test_reuses_linked_project(tmp_path, monkeypatch):
    engine, Session = await _make_session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-1", name="已有项目", files=[], file_count=0,
                      total_size=0, owner_id="u-1"))
        s.add(Intent(id="i-3", user_input="加个用户模块", project_id="p-1",
                     status="parsed", owner_id="u-1",
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-3", intent_id="i-3", owner_id="u-1", status="completed",
                   created_at=_now(), updated_at=_now()))
        s.add(_code_subtask("t-3"))
        await s.commit()

        await ee._save_code_to_project(s, await s.get(Task, "t-3"))

    async with Session() as s:
        count = (await s.execute(select(func.count()).select_from(Project))).scalar()
        project = await s.get(Project, "p-1")
    assert count == 1
    assert project.file_count == 1
    assert (tmp_path / "projects" / "p-1" / "app/models/user.py").is_file()
    await engine.dispose()


# ─── 4. 关联的项目已不存在 → 重建而不是丢弃产物 ──────────────────────

@pytest.mark.asyncio
async def test_recreates_project_when_linked_one_missing(tmp_path, monkeypatch):
    engine, Session = await _make_session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Intent(id="i-4", user_input="删掉项目后重跑", project_id="gone-project",
                     status="parsed", owner_id="u-2",
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-4", intent_id="i-4", owner_id="u-2", status="completed",
                   created_at=_now(), updated_at=_now()))
        s.add(_code_subtask("t-4", node_id="2"))
        await s.commit()

        await ee._save_code_to_project(s, await s.get(Task, "t-4"))

    async with Session() as s:
        projects = (await s.execute(select(Project))).scalars().all()
        intent = await s.get(Intent, "i-4")
    assert len(projects) == 1
    assert projects[0].id != "gone-project"
    assert projects[0].owner_id == "u-2"
    assert intent.project_id == projects[0].id
    await engine.dispose()


# ─── 5. 自动项目名：取首行、限长、空输入有兜底 ───────────────────────

def test_auto_project_name():
    long_input = "做一个带登录注册的电商后台管理系统，需要商品、订单、支付" * 3
    name = _auto_project_name(Intent(id="abcdef123456", user_input=long_input))
    assert len(name) <= 24
    assert name.startswith("做一个带登录注册")

    multiline = _auto_project_name(Intent(id="x", user_input="第一行标题\n详细描述"))
    assert multiline == "第一行标题"

    fallback = _auto_project_name(Intent(id="abcdef123456", user_input="   "))
    assert fallback == "任务abcdef12"


# ─── 6. 意图解析：LLM 调用期间不占用数据库连接 ───────────────────────

@pytest.mark.asyncio
async def test_parse_intent_releases_db_before_llm(tmp_path, monkeypatch):
    from app.core import intent_parser

    engine, Session = await _make_session(tmp_path)
    observed: dict = {}

    async def _context(text_in, db, owner_id=None, scope=None):
        await db.execute(text("SELECT 1"))  # 真实读事务
        observed["in_tx_before_llm"] = db.in_transaction()
        return ""

    async def _skills(db, **kwargs):
        await db.execute(text("SELECT 1"))
        return ""

    async def _model_config(db, owner_id=None):
        await db.execute(text("SELECT 1"))
        return object()

    async def _chat(config, messages, temperature=0.3, profile="flash"):
        observed["in_tx_during_llm"] = db_session.in_transaction()
        return '{"subtasks": []}'

    monkeypatch.setattr(intent_parser, "get_context_for_intent", _context)
    monkeypatch.setattr(intent_parser, "get_skills_system_prompt", _skills)
    monkeypatch.setattr(intent_parser, "resolve_first_agent_config", _model_config)
    monkeypatch.setattr(intent_parser, "chat_completion_with_config", _chat)

    async with Session() as db_session:
        await intent_parser.parse_intent("写个接口", db_session, owner_id="u-1")

    # 检索阶段确实开了事务……
    assert observed["in_tx_before_llm"] is True
    # ……但调用 LLM 前必须已经结束，连接归还给池
    assert observed["in_tx_during_llm"] is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_parse_intent_tolerates_db_none(monkeypatch):
    """db=None（单测/离线解析）时不能被 commit 逻辑打断。"""
    from app.core import intent_parser

    async def _context(text_in, db, owner_id=None, scope=None):
        return ""

    async def _skills(db, **kwargs):
        return ""

    async def _model_config(db, owner_id=None):
        return object()

    async def _chat(config, messages, temperature=0.3, profile="flash"):
        return '{"subtasks": []}'

    monkeypatch.setattr(intent_parser, "get_context_for_intent", _context)
    monkeypatch.setattr(intent_parser, "get_skills_system_prompt", _skills)
    monkeypatch.setattr(intent_parser, "resolve_first_agent_config", _model_config)
    monkeypatch.setattr(intent_parser, "chat_completion_with_config", _chat)

    result = await intent_parser.parse_intent("写个接口", None)
    assert result["subtasks"] == []


# ─── 7. 旧意图没有 owner_id → 用任务归属兜底 ─────────────────────────

@pytest.mark.asyncio
async def test_autocreated_project_inherits_task_owner_when_intent_lacks_it(tmp_path, monkeypatch):
    engine, Session = await _make_session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Intent(id="i-5", user_input="旧数据迁移后重跑", project_id=None,
                     status="parsed", owner_id=None,
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-5", intent_id="i-5", owner_id="u-legacy", status="completed",
                   created_at=_now(), updated_at=_now()))
        s.add(_code_subtask("t-5", node_id="3"))
        await s.commit()

        await ee._save_code_to_project(s, await s.get(Task, "t-5"))

    async with Session() as s:
        project = (await s.execute(select(Project))).scalars().one()
    assert project.owner_id == "u-legacy"
    await engine.dispose()
