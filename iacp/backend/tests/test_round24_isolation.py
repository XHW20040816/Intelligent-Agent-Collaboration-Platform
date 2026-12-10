"""第 24 轮：沙箱隔离 + TS 假阳性 + 跨进程项目写锁 + broken 续跑。

这一轮处理的都是"默认配置下就在骗人"的问题：

1. 沙箱 import 阶段以前是真 `import` 入口模块——默认配置下等于执行了一遍
   LLM 生成的顶层代码（连数据库、读环境变量），而 run 阶段却以"有风险"为由
   默认关闭。现在的跨文件检查是纯 AST，执行变成显式开关。
2. TS 项目只跑 `node --check`：.ts 文件根本进不去，类型错误一律漏过，
   `ok=True` 会输出"验证通过"。现在跑 `tsc --noEmit`，没条件跑就标 degraded。
3. 项目写锁是进程内的：多 worker 下两边各读一份 `project.files` 再整列覆盖，
   后写的把先写的文件记录抹掉。现在加 Redis 锁 + 行锁 + 提交前强制重读。
4. completed 但 broken 的任务不能续跑，只能整任务重跑。现在只重跑坏文件的
   归属节点。
"""
from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import execution_engine as ee
from app.core import sandbox
from app.core.sandbox import verify_project
from app.models.base import Base
from app.models.intent import Intent
from app.models.project import Project
from app.models.task import SubTask, Task


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path, name="round24.db"):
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


# ─── 1. 沙箱不再执行生成代码 ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_import_check_never_executes_generated_code(tmp_path, monkeypatch):
    """顶层就 raise 的模块，静态检查必须通过、且不能被真导入。

    以前这里会 `import app.main`，等于在默认配置下把生成代码跑了一遍。
    """
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "boom.py").write_text(
        'raise RuntimeError("这段代码被真的执行了")\n', encoding="utf-8"
    )
    (tmp_path / "app" / "main.py").write_text(
        "from app.boom import nothing\n\napp = object()\n", encoding="utf-8"
    )

    called: list[str] = []

    async def forbidden(root, entry, timeout):  # noqa: ANN001
        called.append(entry)
        raise AssertionError("默认配置不应执行生成代码")

    monkeypatch.setattr(sandbox, "_import_entry", forbidden)

    result = await verify_project(tmp_path, language="python", entry_points=["app/main.py"])
    assert called == []
    assert result.ok is True
    assert [s.name for s in result.stages] == ["compile", "import"]


@pytest.mark.asyncio
async def test_sandbox_env_does_not_leak_secrets(monkeypatch):
    """子进程环境是白名单构造的：生成代码拿不到 DATABASE_URL / API Key。"""
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host/db")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("JWT_SECRET_KEY", "jwt-secret")

    env = sandbox._sandbox_env()
    assert "DATABASE_URL" not in env
    assert "OPENAI_API_KEY" not in env
    assert "JWT_SECRET_KEY" not in env
    # 跑 python/node 必需的东西还得在
    assert "PATH" in env
    assert env["IACP_SANDBOX"] == "1"


def test_real_import_execution_is_opt_in():
    """真实执行生成代码必须显式打开，不能是默认行为。"""
    from app.config import Settings

    assert Settings().sandbox_import_exec is False


@pytest.mark.asyncio
async def test_static_import_check_still_catches_missing_module(tmp_path):
    """不执行代码，也要能抓住跨文件 import 写错。"""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "main.py").write_text(
        "from app.models import User\n", encoding="utf-8"
    )

    result = await verify_project(tmp_path, language="python", entry_points=["app/main.py"])
    stage = next(s for s in result.stages if s.name == "import")
    assert stage.ok is False
    assert "内部模块缺失" in stage.errors[0]
    assert result.broken_files == ["app/main.py"]


# ─── 2. TS 项目不再假阳性 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_typescript_without_deps_is_degraded_not_passed(tmp_path):
    """没有 node_modules 时不能谎称"验证通过"，要标成验证强度不足。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text("export const a = 1\n", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"target": "ES2020"}, "include": ["src"]}', encoding="utf-8"
    )

    result = await verify_project(tmp_path, language="typescript")
    assert result.ok is True
    assert result.degraded, "缺依赖必须降级，而不是静默通过"
    # 具体措辞不重要，重要的是：不能出现"验证通过"这种结论，
    # 且必须自报"没真验过"（verified=False）
    assert "验证通过" not in result.summary()
    assert result.verified is False
    assert result.to_dict()["degraded"]


@pytest.mark.asyncio
async def test_typescript_type_error_is_caught(tmp_path, monkeypatch):
    """类型错误（少传参数/返回值不匹配）必须判失败。

    用桩 tsc 而不是真实 TypeScript：真 tsc 依赖前端 node_modules，后端
    CI 里没有，用例会被静默跳过（"类型错误能被判失败"这条回归等于没跑）。
    桩只吐一条符合 tsc 真实格式的诊断，验证的是沙箱对诊断的解析与归因。
    """
    node = shutil.which("node")
    assert node is not None, "需要 Node.js 运行桩 tsc"

    (tmp_path / "src").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "src" / "bad.ts").write_text(
        "export function twice(n: number): string {\n  return n * 2;\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true, "noEmit": true, "target": "ES2020",'
        ' "module": "ESNext", "moduleResolution": "node", "skipLibCheck": true},'
        ' "include": ["src"]}',
        encoding="utf-8",
    )
    stub = tmp_path / "fake_tsc.js"
    stub.write_text(
        'console.log("src/bad.ts(2,3): error TS2322: Type \'number\' is not'
        ' assignable to type \'string\'.");\nprocess.exit(2);\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sandbox, "_find_tsc", lambda: [node, str(stub)])

    result = await verify_project(tmp_path, language="typescript")
    assert result.ok is False
    assert result.broken_files == ["src/bad.ts"]
    stage = next(s for s in result.stages if s.name == "typecheck")
    assert "TS2322" in stage.errors[0]


# ─── 3. 项目写盘不再丢文件记录 ───────────────────────────────────────

@pytest.mark.asyncio
async def test_project_files_survive_stale_snapshot(tmp_path, monkeypatch):
    """A 拿着旧快照写盘，不能把 B 刚提交的文件记录抹掉。

    多 worker 下这就是真实场景：两边各自 read-modify-write 同一个 JSON 列。
    """
    engine, Session = await _session(tmp_path, "writelock.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="用户服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        for tid in ("t-1", "t-2"):
            s.add(Task(id=tid, intent_id="i-1", owner_id="u-1", status="running",
                       dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s1, Session() as s2:
        task1 = await s1.get(Task, "t-1")
        task2 = await s2.get(Task, "t-2")
        await s1.commit()  # s1 记住的是 files=[] 的旧快照，且不再占着事务

        await ee._persist_planned(s2, task2, {
            "app/b.py": {"content": "b = 1\n", "language": "python",
                         "owners": ["2"], "nodes": ["2"]},
        }, phase="node")
        await s2.commit()

        await ee._persist_planned(s1, task1, {
            "app/a.py": {"content": "a = 1\n", "language": "python",
                         "owners": ["1"], "nodes": ["1"]},
        }, phase="node")
        await s1.commit()

    async with Session() as s:
        project = await s.get(Project, "p-1")
        paths = {f["path"] for f in project.files}
        assert paths == {"app/a.py", "app/b.py"}
        assert project.file_count == 2

    await engine.dispose()


@pytest.mark.asyncio
async def test_auto_created_project_id_is_stable(tmp_path, monkeypatch):
    """同一意图并发首次落盘，只能有一个项目（ID 由意图派生）。"""
    engine, Session = await _session(tmp_path, "projid.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    async with Session() as s:
        s.add(Intent(id="i-1", user_input="用户服务", owner_id="u-1", status="parsed",
                     parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="running",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        await ee._persist_planned(s, task, {
            "app/a.py": {"content": "a = 1\n", "language": "python",
                         "owners": ["1"], "nodes": ["1"]},
        }, phase="node")
        await s.commit()
        first = (await s.execute(select(Project))).scalars().all()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        await ee._persist_planned(s, task, {
            "app/b.py": {"content": "b = 1\n", "language": "python",
                         "owners": ["2"], "nodes": ["2"]},
        }, phase="node")
        await s.commit()
        second = (await s.execute(select(Project))).scalars().all()

    assert len(first) == 1 and len(second) == 1
    assert first[0].id == second[0].id
    await engine.dispose()


# ─── 4. broken 任务也能续跑，且只重跑坏文件的节点 ────────────────────

@pytest.mark.asyncio
async def test_resume_repairs_only_broken_nodes(tmp_path, monkeypatch):
    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "repair.db")
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")

    started: list[str] = []

    def fake_run(task_id, preclaimed=False):
        started.append(task_id)

    async def fake_clear(task_id):
        return None

    monkeypatch.setattr("app.core.execution_router.dispatch_background", fake_run)
    monkeypatch.setattr(ex, "clear_cancellation", fake_clear)

    async with Session() as s:
        s.add(Project(
            id="p-1", name="订单服务", owner_id="u-1", status="broken",
            files=[{"path": "app/api/orders.py", "size": 10}], file_count=1, total_size=10,
            status_detail={
                "outcome": "completed",
                "task_id": "t-1",
                "broken_nodes": ["2"],
                "broken_files": ["app/api/orders.py"],
            },
            verify={"ok": False, "stages": [
                {"name": "compile", "ok": False,
                 "errors": ["app/api/orders.py: 语法错误"]},
            ]},
            created_at=_now(), updated_at=_now(),
        ))
        s.add(Intent(id="i-1", user_input="订单服务", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="模型层",
                      status="completed", input_data={},
                      output_data={"files": {"app/models/order.py": "class Order:\n    pass\n"}},
                      created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s2", task_id="t-1", node_id="2", description="接口层",
                      status="completed", input_data={"files": ["app/api/orders.py"]},
                      output_data={"files": {"app/api/orders.py": "def broken(:\n"}},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        res = await ex.resume_execution("t-1", _req(), s)

    assert res["mode"] == "repair_broken"
    assert res["resumed_nodes"] == ["2"]
    assert res["kept_nodes"] == ["1"]
    assert res["broken_files"] == ["app/api/orders.py"]

    await asyncio.sleep(0)
    async with Session() as s:
        task = await s.get(Task, "t-1")
        assert task.status == "pending"
        nodes = {st.node_id: st for st in (await s.execute(select(SubTask))).scalars().all()}
        assert nodes["1"].status == "completed"
        assert nodes["2"].status == "pending"
        assert nodes["2"].output_data is None
        # 编译错误被回灌，模型知道要修什么
        assert "语法错误" in (nodes["2"].input_data or {}).get("_repair_hint", "")
    await engine.dispose()


@pytest.mark.asyncio
async def test_resume_completed_but_healthy_is_rejected(tmp_path):
    from fastapi import HTTPException

    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "healthy.db")
    async with Session() as s:
        s.add(Project(id="p-1", name="ok", owner_id="u-1", status="ready",
                      files=[], file_count=0, total_size=0,
                      status_detail={"broken_nodes": [], "broken_files": []},
                      created_at=_now(), updated_at=_now()))
        s.add(Intent(id="i-1", user_input="x", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        with pytest.raises(HTTPException) as err:
            await ex.resume_execution("t-1", _req(), s)
    assert err.value.status_code == 400
    await engine.dispose()


@pytest.mark.asyncio
async def test_resume_broken_with_only_legacy_files_is_rejected(tmp_path):
    """坏文件不是本任务产出的，重跑也修不到，必须说清楚而不是白跑一轮。"""
    from fastapi import HTTPException

    from app.api.v1 import executions as ex

    engine, Session = await _session(tmp_path, "legacy.db")
    async with Session() as s:
        s.add(Project(id="p-1", name="ok", owner_id="u-1", status="broken",
                      files=[], file_count=0, total_size=0,
                      status_detail={"broken_nodes": [], "broken_files": ["legacy/old.py"]},
                      created_at=_now(), updated_at=_now()))
        s.add(Intent(id="i-1", user_input="x", project_id="p-1", owner_id="u-1",
                     status="parsed", parsed={}, created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={}, created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        with pytest.raises(HTTPException) as err:
            await ex.resume_execution("t-1", _req(), s)
    assert err.value.status_code == 409
    assert "历史遗留" in str(err.value.detail)
    await engine.dispose()
