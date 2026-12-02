"""第 32 轮：四个遗留问题的收口。

1. 容器隔离：生成代码在 Docker 容器内执行（无网络、不挂载宿主目录），
   拿不到容器时如实降级；SANDBOX_DOCKER_ISOLATION=on 时 fail-closed。
2. 静态导入检查覆盖动态导入：字面量 __import__ 静态解析；非字面量记 degraded。
3. 第五种项目状态 unverified：验证有缺口的完整项目不再是"就绪·未全验"。
4. 限流改滑动窗口：任意连续窗口内不超过 limit 次（窗口边界无 2 倍突刺）。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.core import container as container_mod
from app.core import redis_client
from app.core import sandbox as sandbox_mod
from app.core import submit_limits
from app.core.sandbox import _static_import_check, verify_project
from fastapi import HTTPException


# ─── 1. 容器隔离 ─────────────────────────────────────────────────────


def _py_project(tmp_path: Path) -> Path:
    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "main.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n", encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    return tmp_path


@pytest.mark.asyncio
async def test_off_mode_executes_on_host_without_docker(tmp_path, monkeypatch):
    """off 模式：走主机进程限制，完全不碰 docker，note 如实说明局限。"""
    d = _py_project(tmp_path)
    docker_calls = []

    async def no_docker(*a, **kw):
        docker_calls.append(1)
        return False

    monkeypatch.setattr(container_mod, "docker_ready", no_docker)
    r = await verify_project(d, language="python", entry_points=["app/main.py"], allow_run=True)
    assert docker_calls == []
    run_stage = next(s for s in r.stages if s.name == "run")
    assert any("不隔离网络与文件系统" in w for w in run_stage.warnings)


def _patch_run_cmd(monkeypatch, host_calls, behavior):
    """只拦截"执行生成代码"的调用；compileall 等编译命令放行（返回成功）。"""
    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kw):
        if any(isinstance(a, str) and "compileall" in a for a in args):
            return 0, "", ""
        host_calls.append(args)
        return behavior
    monkeypatch.setattr(sandbox_mod, "_run_cmd", fake_run_cmd)


@pytest.mark.asyncio
async def test_auto_mode_falls_back_with_degraded(tmp_path, monkeypatch):
    """auto 模式拿不到容器：回退主机执行，但必须记 degraded，不能装作隔离了。"""
    d = _py_project(tmp_path)
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "auto")

    async def no_docker(*a, **kw):
        return False

    host_calls: list[list[str]] = []
    _patch_run_cmd(monkeypatch, host_calls, (124, "", ""))  # 活着 = 启动成功
    monkeypatch.setattr(container_mod, "docker_ready", no_docker)
    r = await verify_project(d, language="python", entry_points=["app/main.py"], allow_run=True)
    assert host_calls  # 确实回退到了主机执行
    run_stage = next(s for s in r.stages if s.name == "run")
    assert run_stage.ok is True
    assert run_stage.degraded and "容器隔离不可用" in run_stage.degraded
    assert any("容器隔离不可用" in x for x in r.degraded)  # 汇总到项目结论


@pytest.mark.asyncio
async def test_on_mode_refuses_without_docker(tmp_path, monkeypatch):
    """on 模式拿不到容器：拒绝执行生成代码，绝不偷偷跑在主机上。"""
    d = _py_project(tmp_path)
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "on")

    async def no_docker(*a, **kw):
        return False

    host_calls: list[list[str]] = []

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kw):
        if any(isinstance(a, str) and "compileall" in a for a in args):
            return 0, "", ""
        host_calls.append(args)
        raise AssertionError("on 模式下不允许在主机上执行生成代码")

    monkeypatch.setattr(container_mod, "docker_ready", no_docker)
    monkeypatch.setattr(sandbox_mod, "_run_cmd", fake_run_cmd)
    r = await verify_project(d, language="python", entry_points=["app/main.py"], allow_run=True)
    assert r.ok is False
    assert not host_calls  # 生成代码一次都没执行
    run_stage = next(s for s in r.stages if s.name == "run")
    assert container_mod.ISOLATION_REFUSAL_MARK in "\n".join(run_stage.errors)


@pytest.mark.asyncio
async def test_container_mode_runs_inside_docker(tmp_path, monkeypatch):
    """auto 模式拿到容器：生成代码在容器里跑，不走主机 _run_cmd。"""
    d = _py_project(tmp_path)
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "auto")
    host_calls: list[list[str]] = []
    container_calls: list[dict] = []

    async def ready(*a, **kw):
        return True

    async def ensure_image(language, context, build_timeout):
        assert language == "python"
        return "iacp-sbx:test", ""

    async def run_in_container(tag, args, timeout, env_extra=None):
        container_calls.append({"tag": tag, "args": args, "env": env_extra})
        return 124, "", ""

    host_calls: list[list[str]] = []
    _patch_run_cmd(monkeypatch, host_calls, (124, "", ""))
    monkeypatch.setattr(container_mod, "docker_ready", ready)
    monkeypatch.setattr(container_mod, "ensure_image", ensure_image)
    monkeypatch.setattr(container_mod, "run_in_container", run_in_container)

    r = await verify_project(d, language="python", entry_points=["app/main.py"], allow_run=True)
    assert container_calls and host_calls == []
    run_stage = next(s for s in r.stages if s.name == "run")
    assert run_stage.ok is True
    # 容器内执行要声明无网络/不挂载宿主目录；主机路径不该传进容器环境
    assert any("--network none" in w for w in run_stage.warnings)
    assert container_calls[0]["args"][0] == "python3"
    assert not (container_calls[0]["env"] or {}).get("PYTHONPATH", "").startswith(str(d))


@pytest.mark.asyncio
async def test_container_timeout_kills_container(monkeypatch):
    """容器超时被杀后，docker CLI 死了但容器还活着，必须 docker rm -f 兜底。"""
    killed: list[list[str]] = []

    async def docker_cmd(args, timeout):
        if args[:2] == ["rm", "-f"]:
            killed.append(args)
            return 0, "", ""
        return 124, "", ""  # run 超时

    monkeypatch.setattr(container_mod, "_docker_cmd", docker_cmd)
    code, out, err = await container_mod.run_in_container("iacp-sbx:x", ["python3", "app/main.py"], timeout=5)
    assert code == 124
    assert killed and killed[0][2].startswith("iacp-sbx-")


def test_dockerfile_uses_lockfile_and_omits_dev_deps(tmp_path):
    (tmp_path / "package.json").write_text('{"name":"x"}', encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    df = container_mod._dockerfile_for("typescript", tmp_path)
    assert df is not None and "npm ci" in df and "--omit=dev" in df
    assert container_mod._dockerfile_for("typescript", tmp_path.parent) is None


# ─── 2. 动态导入的静态覆盖 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_literal_dynamic_import_resolved_statically(tmp_path):
    d = tmp_path
    (d / "app").mkdir()
    (d / "app" / "__init__.py").write_text("", encoding="utf-8")
    (d / "app" / "main.py").write_text(
        'mod = __import__("app.not_here")\nprint(mod)\n', encoding="utf-8"
    )
    stage, broken = _static_import_check(d)
    assert stage.ok is False
    assert any("app.not_here" in e for e in stage.errors)
    assert "app/main.py" in broken
    assert not stage.degraded  # 字面量已解析，不再降级


@pytest.mark.asyncio
async def test_non_literal_dynamic_import_marks_degraded(tmp_path):
    d = tmp_path
    (d / "pkg").mkdir()
    (d / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (d / "pkg" / "main.py").write_text(
        'import importlib\nname = "pkg.main"\nmod = importlib.import_module(name)\n',
        encoding="utf-8",
    )
    stage, _broken = _static_import_check(d)
    assert stage.ok is True  # 静态检查确实挑不出错
    assert stage.degraded and "动态导入" in stage.degraded and "pkg/main.py:3" in stage.degraded


# ─── 3. unverified 状态 ──────────────────────────────────────────────

def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _session(tmp_path, name="round32.db"):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.models.base import Base

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_finalize_degraded_project_is_unverified(tmp_path, monkeypatch):
    """节点全部完成、无编译错误，但验证有缺口 → unverified 而非 ready。"""
    from app.core import execution_engine as ee
    from app.core.sandbox import SandboxResult, StageResult
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import SubTask, Task

    async def degraded_verify(root, **kw):
        r = SandboxResult(
            ok=True, language="python", verified=True,
            stages=[StageResult("compile", True)],
        )
        r.degraded.append("未做启动验证（SANDBOX_RUN_ENABLED=false）")
        return r

    monkeypatch.setattr(sandbox_mod, "verify_project", degraded_verify)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    (tmp_path / "projects" / "p-1").mkdir(parents=True)

    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add(Project(id="p-1", name="演示", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="写个工具", project_id="p-1",
                     owner_id="u-1", status="parsed", parsed={},
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": []}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="主模块",
                      status="completed", input_data={"files": ["m.py"]},
                      output_data={"files": {"m.py": "x = 1\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        result = await ee._finalize_project(s, task, "completed")
        assert result["status"] == "unverified"
        project = await s.get(Project, "p-1")
        assert project.status == "unverified"
        assert "编译验证通过" not in project.status_detail["message"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_fully_verified_project_is_ready(tmp_path, monkeypatch):
    """验证全做完（verified=True、无降级）→ 仍是 ready。"""
    from app.core import execution_engine as ee
    from app.core.sandbox import SandboxResult, StageResult
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import SubTask, Task

    async def full_verify(root, **kw):
        return SandboxResult(
            ok=True, language="python", verified=True,
            stages=[StageResult("compile", True)],
        )

    monkeypatch.setattr(sandbox_mod, "verify_project", full_verify)
    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    (tmp_path / "projects" / "p-1").mkdir(parents=True)

    engine, Session = await _session(tmp_path)
    async with Session() as s:
        s.add(Project(id="p-1", name="演示", files=[], file_count=0, total_size=0,
                      owner_id="u-1", status="building"))
        s.add(Intent(id="i-1", user_input="写个工具", project_id="p-1",
                     owner_id="u-1", status="parsed", parsed={},
                     created_at=_now(), updated_at=_now()))
        s.add(Task(id="t-1", intent_id="i-1", owner_id="u-1", status="completed",
                   dag_definition={"project": {"language": "python",
                                               "entry_points": []}},
                   created_at=_now(), updated_at=_now()))
        s.add(SubTask(id="s1", task_id="t-1", node_id="1", description="主模块",
                      status="completed", input_data={"files": ["m.py"]},
                      output_data={"files": {"m.py": "x = 1\n"},
                                   "language": "python"},
                      created_at=_now(), updated_at=_now()))
        await s.commit()

    async with Session() as s:
        task = await s.get(Task, "t-1")
        result = await ee._finalize_project(s, task, "completed")
        assert result["status"] == "ready"
    await engine.dispose()


# ─── 4. 滑动窗口限流 ─────────────────────────────────────────────────


@pytest.fixture
def local_sliding(monkeypatch):
    """让滑动窗口走进程内降级路径（可注入虚拟时钟）。"""
    clock = {"now": 1000.0}
    store: dict[str, list] = {}

    class _FakeTime:
        @staticmethod
        def time():
            return clock["now"]

    async def no_redis(*a, **kw):
        raise RuntimeError("no redis in this test")

    monkeypatch.setattr(redis_client.time, "time", _FakeTime.time)
    monkeypatch.setattr(redis_client, "get_redis", no_redis)
    monkeypatch.setattr(redis_client, "_fallback_sliding", store)
    monkeypatch.setattr(redis_client, "get_effective_worker_count", lambda: 1)
    return clock, store


@pytest.mark.asyncio
async def test_sliding_window_no_boundary_burst(local_sliding, monkeypatch):
    """固定窗口的 2 倍突刺：窗口尾部打满后翻页即清零放行。
    滑动窗口在任意连续 window 秒内都不超过 limit 次。"""
    clock, store = local_sliding
    monkeypatch.setattr(settings, "submit_limit_window_seconds", 60)

    clock["now"] = 1000.0
    for _ in range(5):
        # 第 1000~1004 秒各提交一次，固定窗口的 16 号桶（1000//60）装满
        await submit_limits.check_submit_quota("u", "task", limit=5)
        clock["now"] += 1

    # 1025 秒：固定窗口已翻到 17 号桶（计数清零），会放行第 6 次；
    # 滑动窗口看的是"最近 60 秒"，前 5 次都还在窗口内 → 必须拒绝
    clock["now"] = 1025.0
    with pytest.raises(HTTPException) as exc:
        await submit_limits.check_submit_quota("u", "task", limit=5)
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_sliding_window_releases_with_age(local_sliding):
    clock, _store = local_sliding
    window = 60
    for _ in range(3):
        await redis_client.rate_limit_sliding_hit("k2", window)
    clock["now"] += window + 1  # 全部滑出窗口
    assert await redis_client.rate_limit_sliding_count("k2", window) == 0


@pytest.mark.asyncio
async def test_sliding_window_multiworker_fail_closed(monkeypatch):
    """多 worker 且 Redis 不可用：拒绝提交而不是放行。"""
    async def boom(*a, **kw):
        raise RuntimeError("redis down")

    monkeypatch.setattr(redis_client, "get_effective_worker_count", lambda: 2)
    monkeypatch.setattr(redis_client, "get_redis", boom)
    with pytest.raises(HTTPException) as exc:
        await submit_limits.check_submit_quota("u", "intent", limit=5)
    assert exc.value.status_code == 503
