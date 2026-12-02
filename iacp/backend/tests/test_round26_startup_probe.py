"""第 26 轮：启动验证的假阳性 —— "能导入"不等于"能起来"。

上一轮修掉了类型检查与"没验却说验过"的三处假阳性，但 run 阶段本身还有一个
更直接的假阳性：

    `python app/main.py` 对一个只有 `app = FastAPI()` 的文件，import 完就
    以 returncode=0 退出。原实现只看 returncode，于是判定 run 通过，
    项目结论是"编译验证通过"——而它永远不会监听任何端口。

同时，默认配置 `SANDBOX_RUN_ENABLED=false` 时 run 阶段整个不执行，也不记
degraded，项目页照样写"编译验证通过"。这两件事叠加，"能起来"依旧是未验证
的承诺。

这一轮的判据：
    - 超时仍存活            → 真的在提供服务
    - 提前退出 + 有启动动作 → 失败
    - 提前退出 + 无启动动作 → degraded（只证明能导入）
    - 端口占用 / 没开 run   → degraded（没验到 ≠ 验过）
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.core import sandbox as sandbox_mod
from app.core.sandbox import _SERVER_LAUNCH_RE, _pick_entries, verify_project


def _project(main_code: str, *, layout: str = "app/main.py") -> Path:
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="probe_case_"))
    target = root / layout
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent != root:
        (target.parent / "__init__.py").write_text("", encoding="utf-8")
    target.write_text(main_code, encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def stub_os_limits(monkeypatch):
    """CI/托管桌面的父进程可能已在 Windows Job 里，无法嵌套 Job Object。

    这里 stub 掉 OS 资源限制，让本文件的测试只验证"启动判定"逻辑；
    Job Object 本身由 test_round30_process_limits.py 单独验证。
    """
    class _FakeLimiter:
        def __init__(self, *args, **kwargs):
            pass

        def create_job(self):
            return True

        def attach(self, proc):
            return True

        def terminate_tree(self, proc):
            try:
                proc.kill()
            except Exception:
                pass

        def close(self):
            pass

        def preexec_fn(self):
            return lambda: None

    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", _FakeLimiter)


SERVICE_NO_LAUNCH = (
    "from fastapi import FastAPI\n"
    "\n"
    "app = FastAPI()\n"
    "\n"
    "@app.get('/')\n"
    "def root():\n"
    "    return {'ok': True}\n"
)

SERVICE_LAUNCH_NOT_EXECUTED = (
    "import uvicorn\n"
    "from fastapi import FastAPI\n"
    "\n"
    "app = FastAPI()\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    if False:\n"
    "        uvicorn.run(app)\n"
)

PLAIN_SCRIPT = "print('hello')\n"


@pytest.mark.asyncio
async def test_service_entry_without_launch_is_degraded():
    """只有 FastAPI() 没有 uvicorn.run：不能算"启动验证通过"。"""
    root = _project(SERVICE_NO_LAUNCH)
    result = await verify_project(
        root, language="python", entry_points=["app/main.py"], allow_run=True
    )

    run_stage = next((s for s in result.stages if s.name == "run"), None)
    assert run_stage is not None, "run 阶段应当执行"
    assert run_stage.ok is True, "这不是项目坏了，只是没验到"
    assert "没有服务启动块" in run_stage.degraded
    assert result.ok is True
    # 关键：结论不能是"编译验证通过"
    assert result.degraded
    assert result.summary() != "编译验证通过"
    assert "未完成完整验证" in result.summary()


@pytest.mark.asyncio
async def test_entry_declares_launch_but_exits_is_failure():
    """入口里写了 uvicorn.run 却没执行到，进程以 0 退出 → 必须判失败。"""
    root = _project(SERVICE_LAUNCH_NOT_EXECUTED)
    result = await verify_project(
        root, language="python", entry_points=["app/main.py"], allow_run=True
    )

    run_stage = next((s for s in result.stages if s.name == "run"), None)
    assert run_stage is not None
    assert run_stage.ok is False
    assert any("直接退出" in e for e in run_stage.errors)
    assert result.ok is False
    assert "app/main.py" in result.broken_files


@pytest.mark.asyncio
async def test_plain_script_is_not_penalized():
    """一次性脚本正常跑完，不该被标成 degraded。"""
    root = _project(PLAIN_SCRIPT, layout="main.py")
    result = await verify_project(root, language="python", allow_run=True)

    run_stage = next((s for s in result.stages if s.name == "run"), None)
    assert run_stage is not None
    assert run_stage.ok is True
    assert run_stage.degraded == ""
    assert result.degraded == []
    assert result.summary() == "编译验证通过"


@pytest.mark.asyncio
async def test_run_disabled_reports_degraded_for_service():
    """默认配置没开 run：服务型项目必须标明"没启动过"。"""
    root = _project(SERVICE_NO_LAUNCH)
    result = await verify_project(
        root, language="python", entry_points=["app/main.py"], allow_run=False
    )

    assert result.ok is True
    assert any("SANDBOX_RUN_ENABLED" in d for d in result.degraded)
    assert "未完成完整验证" in result.summary()


@pytest.mark.asyncio
async def test_run_disabled_script_project_stays_clean():
    """没开 run 时，纯脚本项目不应被扣上"未验证"的帽子。"""
    root = _project(PLAIN_SCRIPT, layout="main.py")
    result = await verify_project(root, language="python", allow_run=False)

    assert result.ok is True
    assert result.degraded == []
    assert result.summary() == "编译验证通过"


@pytest.mark.asyncio
async def test_port_in_use_is_degraded_not_broken(monkeypatch):
    """本机端口被占用是环境问题，不能把项目判成编译失败。"""
    import sys

    real_run_cmd = sandbox_mod._run_cmd

    async def fake_run_cmd(args, cwd, timeout, env_extra=None, **kwargs):
        # 只拦截"启动入口"那一次调用，编译阶段仍然走真实命令
        if args and args[0] == sys.executable and any(a.endswith("main.py") for a in args[1:]):
            return 1, "", "ERROR: [Errno 98] Address already in use"
        return await real_run_cmd(args, cwd, timeout, env_extra)

    monkeypatch.setattr(sandbox_mod, "_run_cmd", fake_run_cmd)
    root = _project(
        "import uvicorn\nfrom fastapi import FastAPI\n"
        "app = FastAPI()\nif __name__ == '__main__':\n    uvicorn.run(app)\n"
    )
    result = await verify_project(
        root, language="python", entry_points=["app/main.py"], allow_run=True
    )

    run_stage = next((s for s in result.stages if s.name == "run"), None)
    assert run_stage is not None
    assert run_stage.ok is True
    assert "端口被占用" in run_stage.degraded
    assert result.ok is True


def test_pick_entries_finds_nested_main():
    """最常见的 FastAPI 布局 app/main.py 必须能作为入口候选。"""
    root = _project(SERVICE_NO_LAUNCH)
    entries = _pick_entries(root, None)
    assert "app/main.py" in entries


def test_asyncio_run_is_not_a_server_launch():
    """asyncio.run(main()) 是一次性脚本的收尾，不是服务启动。"""
    assert _SERVER_LAUNCH_RE.search("asyncio.run(main())") is None
    assert _SERVER_LAUNCH_RE.search("uvicorn.run(app)") is not None
    assert _SERVER_LAUNCH_RE.search("app.run(host='0.0.0.0')") is not None
