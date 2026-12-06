"""第 25 轮：三处"没验证却说验证通过"的假阳性 + 知识库把增强项做成硬依赖。

上一轮修掉了 TS 项目的假阳性（`node --check` 根本不检查 .ts）。同样的错还剩三处：

1. **暂不支持的语言**：Java/Go/C++/未知语言直接 `ok=True` + `skipped=暂不支持`，
   项目被判成 ready 且消息写着"编译验证通过"——一个字都没编译过。
2. **空项目 / 目录不存在 / 关闭沙箱**：同样 `ok=True`，同样谎称通过。
3. **手改文件后**：`project.verify` 还是上一版内容的结论，项目页继续显示
   "验证通过"，直到用户重跑整个任务。

另外一件是真功能问题：知识库（RAG/LLMWiki）本该是增强项，但任一层抛异常
（embedding 模型没下载下来、Chroma 目录被锁）都会让"提交需求"整体失败。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.core import knowledge_base
from app.core import sandbox as sandbox_mod
from app.core.intent_parser import parse_intent
from app.core.sandbox import verify_project
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path, name="round25.db"):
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


# ─── 1. 没真验的，不许叫"验证通过" ────────────────────────────────────

@pytest.mark.asyncio
async def test_unsupported_language_is_not_reported_as_verified(tmp_path):
    """Java/Go 这类暂不支持的语言：ok=True 只能代表"没发现问题"。"""
    (tmp_path / "Main.java").write_text("public class Main {}\n", encoding="utf-8")

    result = await verify_project(tmp_path, language="java")
    assert result.ok is True
    assert result.verified is False
    assert result.degraded and "java" in result.degraded[0]
    assert "验证通过" not in result.summary()


@pytest.mark.asyncio
async def test_unknown_language_from_extension_is_not_verified(tmp_path):
    """没显式声明语言时按扩展名猜；猜不出来也不能说验证通过。"""
    (tmp_path / "main.go").write_text("package main\n", encoding="utf-8")

    result = await verify_project(tmp_path, language="")
    assert result.verified is False
    assert "验证通过" not in result.summary()


@pytest.mark.asyncio
async def test_empty_and_missing_project_are_not_verified(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = await verify_project(empty, language="python")
    assert result.ok is True and result.verified is False
    assert "验证通过" not in result.summary()

    missing = await verify_project(tmp_path / "nope", language="python")
    assert missing.ok is True and missing.verified is False
    assert "验证通过" not in missing.summary()


@pytest.mark.asyncio
async def test_python_project_is_marked_verified(tmp_path):
    """真的有编译过时才允许说"验证通过"。"""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    result = await verify_project(tmp_path, language="python")
    assert result.ok is True
    assert result.verified is True
    assert result.summary() == "编译验证通过"


# ─── 2. 项目状态消息也要跟着诚实 ──────────────────────────────────────

@pytest.mark.asyncio
async def test_finalize_java_project_does_not_claim_verified(tmp_path, monkeypatch):
    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-1", name="演示", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="写个 Java 工具", project_id="p-1",
                     owner_id="u-1", status="parsed", parsed={},
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={"project": {"language": "java", "entry_points": []}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="主类",
                      status="completed", input_data={"files": ["Main.java"]},
                      output_data={"files": {"Main.java": "public class Main {}\n"},
                                   "language": "java"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        result = await ee._finalize_project(s, task, "completed")
        # Java 没做编译验证：不是"就绪"，是独立的第五种状态"未全验"
        assert result["status"] == "unverified"
        project = await s.get(Project, "p-1")
        assert project.status == "unverified"
        detail = project.status_detail
        # 关键：不能出现"编译验证通过"，必须自报"没做编译验证"
        assert "验证通过" not in detail["message"]
        assert "未做编译验证" in detail["message"]
        assert detail["verify_degraded"]
    await engine.dispose()


# ─── 3. 知识库故障不能拖垮"提交需求" ──────────────────────────────────

@pytest.mark.asyncio
async def test_knowledge_query_survives_rag_failure(monkeypatch):
    async def _boom(*a, **kw):
        raise RuntimeError("Can't load tokenizer for 'paraphrase-multilingual-MiniLM-L12-v2'")

    monkeypatch.setattr(knowledge_base.rag, "retrieve_evidence", _boom)

    result = await knowledge_base.query("做个博客", db=None)
    assert result["evidence"] == []
    assert "concepts" in result and "articles" in result


@pytest.mark.asyncio
async def test_parse_intent_survives_knowledge_base_failure(monkeypatch):
    """知识库挂了，意图解析必须照常完成——它本来只是增强项。"""
    import app.core.intent_parser as ip

    async def _boom(*a, **kw):
        raise RuntimeError("chromadb 目录被另一个进程锁住")

    async def _no_skills(*a, **kw):
        return ""

    async def _config(db, owner_id=None):
        return object()

    async def _llm(config, messages, temperature=0.3, profile="flash"):
        return json.dumps(
            {
                "intent_type": "code_generation",
                "target_description": "博客",
                "requirements": [],
                "constraints": {"language": "python"},
                "project_spec": {
                    "language": "python",
                    "entry_points": ["app/main.py"],
                    "file_tree": ["app/main.py"],
                },
                "subtasks": [
                    {"node_id": "1", "agent_type": "code_agent",
                     "description": "入口", "dependencies": [],
                     "files": ["app/main.py"]}
                ],
                "confidence": 0.9,
            }
        )

    monkeypatch.setattr(ip, "get_context_for_intent", _boom)
    monkeypatch.setattr(ip, "get_skills_system_prompt", _no_skills)
    monkeypatch.setattr(ip, "resolve_first_agent_config", _config)
    monkeypatch.setattr(ip, "chat_completion_with_config", _llm)

    parsed = await parse_intent("做个博客", db=None)
    assert parsed["subtasks"][0]["files"] == ["app/main.py"]
    assert parsed["project_spec"]["entry_points"] == ["app/main.py"]


# ─── 4. 手改文件后，旧结论标记为过期 ──────────────────────────────────

@pytest.mark.asyncio
async def test_write_file_marks_verify_stale(tmp_path, monkeypatch):
    from app.api.v1 import projects as projects_api

    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(projects_api, "PROJECTS_DIR", tmp_path / "projects")
    (tmp_path / "projects" / "p-1").mkdir(parents=True)

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", owner_id="u-1", files=[], file_count=0,
                      total_size=0, status="ready",
                      status_detail={"message": "全部 1/1 个节点完成，编译验证通过"},
                      verify={"ok": True, "stages": []},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        body = SimpleNamespace(content="print('hi')\n")
        await projects_api.write_project_file(
            "p-1", "app/main.py", body, _req(), db=s
        )
        project = await s.get(Project, "p-1")
        assert project.status_detail["verify_stale"] is True
        assert "重新验证" in project.status_detail["message"]
        assert "验证通过" not in project.status_detail["message"]
        # 文件记录同步了，不至于列表里查不到
        assert any(f["path"] == "app/main.py" for f in project.files)
    await engine.dispose()


# ─── 5. 人工导入的项目不该被说成"半成品 0/0" ──────────────────────────

@pytest.mark.asyncio
async def test_manual_verify_on_imported_project_is_ready(tmp_path, monkeypatch):
    from app.api.v1 import projects as projects_api

    engine, Session = await _session(tmp_path)
    monkeypatch.setattr(projects_api, "PROJECTS_DIR", tmp_path / "projects")
    (tmp_path / "projects" / "p-2").mkdir(parents=True)
    (tmp_path / "projects" / "p-2" / "a.py").write_text("x = 1\n", encoding="utf-8")

    async def _ok(*a, **kw):
        return sandbox_mod.SandboxResult(
            ok=True, language="python", verified=True,
            stages=[sandbox_mod.StageResult("compile", True)],
        )

    monkeypatch.setattr(sandbox_mod, "verify_project", _ok)

    async with Session() as s:
        s.add(Project(id="p-2", name="导入的", owner_id="u-1", files=[], file_count=0,
                      total_size=0, status=None, status_detail={},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        resp = await projects_api.verify_project_endpoint("p-2", _req(), db=s)
        assert resp["status"] == "ready"
        assert "半成品" not in resp["status_detail"]["message"]
        assert "编译验证通过" in resp["status_detail"]["message"]
    await engine.dispose()


# ─── 6. 规划声明的入口文件没产出，不能算"验证通过" ─────────────────────

@pytest.mark.asyncio
async def test_missing_entry_point_is_broken_and_attributed(tmp_path, monkeypatch):
    """compileall 少一个文件不会报错，入口没生成却会被判"编译验证通过"。

    "能跑起来"的第一前提是入口存在。这里要求：判 broken、能定位回节点
    （自动修复只重跑这个节点），并且消息里说清楚缺的是哪个文件。
    """
    engine, Session = await _session(tmp_path, "round25_entry.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-3", name="用户服务", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-3", user_input="用户服务", project_id="p-3", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(
            id="t-3", intent_id="i-3", owner_id="u-1", status="completed",
            dag_definition={"project": {"language": "python",
                                        "entry_points": ["app/main.py"]}},
            created_at=_now(), updated_at=_now(),
        ))
        # 节点声明了入口 + 模型文件，实际只写了模型文件
        s.add(SubTask(
            id="s3", task_id="t-3", node_id="1", description="模型与入口",
            status="completed",
            input_data={"files": ["app/models/user.py", "app/main.py"]},
            output_data={"files": {"app/models/user.py": "class User:\n    id: int = 0\n"},
                         "language": "python"},
            created_at=_now(), updated_at=_now(),
        ))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-3")
        result = await ee._finalize_project(s, task, "completed")
        assert result["status"] == "broken"
        assert result["missing_entries"] == ["app/main.py"]
        assert result["broken_nodes"] == ["1"]

        project = await s.get(Project, "p-3")
        detail = project.status_detail
        assert "入口文件未生成" in detail["message"]
        assert "app/main.py" in detail["message"]
        assert detail["missing_entries"] == ["app/main.py"]
        # 沙箱本体是过的（没有语法错误），失败来自缺件那一阶段
        entry_stage = next(
            st for st in project.verify["stages"] if st["name"] == "entry"
        )
        assert entry_stage["ok"] is False
        assert "未生成" in entry_stage["errors"][0]
    await engine.dispose()


@pytest.mark.asyncio
async def test_existing_entry_from_previous_task_is_not_missing(tmp_path, monkeypatch):
    """入口是上一轮就有的文件、本次没重写：不算缺件（增量开发的正常情况）。"""
    engine, Session = await _session(tmp_path, "round25_inc.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    pdir = tmp_path / "projects" / "p-4" / "app"
    pdir.mkdir(parents=True)
    (pdir / "main.py").write_text("from app.models.user import User\n", encoding="utf-8")

    async with Session() as s:
        s.add(Project(id="p-4", name="增量", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-4", user_input="加个接口", project_id="p-4", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-4", intent_id="i-4", owner_id="u-1", status="completed",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": ["app/main.py"]}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s4", task_id="t-4", node_id="1", description="模型",
                      status="completed",
                      input_data={"files": ["app/models/user.py"]},
                      output_data={"files": {"app/models/user.py": "class User:\n    pass\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-4")
        result = await ee._finalize_project(s, task, "completed")
        # 没有缺件时不会写这个键（只有出问题才带出来）
        assert not result.get("missing_entries")
        assert result["status"] == "ready"
    await engine.dispose()
