"""严格模式 fail-open 与手动验证入口的滥用保护。

1. sandbox_require_limits=true 时，拿不到 Job Object 必须在 spawn 之前拒绝，
   过去代码只记了失败标记却照样执行生成代码。
2. attach 失败时进程不在 Job 里，TerminateJobObject 杀不到它；严格模式必须
   直接 kill 子进程，并给 wait 加硬上限，否则长任务会让请求永久挂住。
3. 超时同理：只靠 Job 杀进程，在 attach 失败时会退化成"等它自己结束"。
4. 手动「重新验证」是可被登录用户反复点击的 CPU 入口，且两次验证会交错写
   同一项目的 status/verify：按用户限流 + 按项目串行。
"""
from __future__ import annotations

import asyncio
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import projects as projects_mod
from app.config import settings
from app.core import sandbox as sandbox_mod
from app.core.process_limits import has_limit_failure
from app.core.submit_limits import check_submit_quota


class _FakeLimiter:
    def __init__(self, *, create_ok=True, attach_ok=True, terminate_kills=False):
        self.create_ok = create_ok
        self.attach_ok = attach_ok
        self.terminate_kills = terminate_kills
        self.closed = False
        self.terminated = False

    def create_job(self):
        return self.create_ok

    def attach(self, proc):
        return self.attach_ok

    def terminate_tree(self, proc):
        self.terminated = True
        if self.terminate_kills:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def close(self):
        self.closed = True

    def preexec_fn(self):
        return lambda: None


@pytest.mark.asyncio
async def test_strict_mode_refuses_before_spawn_when_job_creation_fails(
    monkeypatch, tmp_path
):
    made: list[_FakeLimiter] = []

    def make_limiter(*args, **kwargs):
        limiter = _FakeLimiter(create_ok=False)
        made.append(limiter)
        return limiter

    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", make_limiter)
    monkeypatch.setattr(settings, "sandbox_require_limits", True)

    code, out, err = await sandbox_mod._run_cmd(
        [sys.executable, "-c", "print('EXECUTED')"],
        cwd=tmp_path, timeout=10, limited=True,
    )

    assert code == 126
    assert "EXECUTED" not in out, "严格模式拿不到资源限制时不能执行生成代码"
    assert has_limit_failure(err)
    assert "已拒绝执行" in err
    assert made and made[0].closed is True


@pytest.mark.skipif(
    sys.platform != "win32", reason="Job Object 附加失败只在 Windows 路径发生"
)
@pytest.mark.asyncio
async def test_attach_failure_kills_child_without_hanging(monkeypatch, tmp_path):
    """Job 里没有这个进程时，TerminateJobObject 是空操作，必须直接 kill。"""
    made: list[_FakeLimiter] = []

    def make_limiter(*args, **kwargs):
        limiter = _FakeLimiter(create_ok=True, attach_ok=False, terminate_kills=False)
        made.append(limiter)
        return limiter

    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", make_limiter)
    monkeypatch.setattr(settings, "sandbox_require_limits", True)

    started = time.monotonic()
    code, _, err = await asyncio.wait_for(
        sandbox_mod._run_cmd(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            cwd=tmp_path, timeout=15, limited=True,
        ),
        timeout=5,
    )
    assert time.monotonic() - started < 5
    assert code == 126 and has_limit_failure(err)
    assert made[0].terminated is True


@pytest.mark.asyncio
async def test_timeout_does_not_hang_when_job_termination_is_noop(monkeypatch, tmp_path):
    made: list[_FakeLimiter] = []

    def make_limiter(*args, **kwargs):
        limiter = _FakeLimiter(create_ok=True, attach_ok=False, terminate_kills=False)
        made.append(limiter)
        return limiter

    monkeypatch.setattr(sandbox_mod, "ProcessLimiter", make_limiter)
    monkeypatch.setattr(settings, "sandbox_require_limits", False)

    started = time.monotonic()
    code, _, _ = await asyncio.wait_for(
        sandbox_mod._run_cmd(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            cwd=tmp_path, timeout=1, limited=True,
        ),
        timeout=5,
    )
    assert code == 124
    assert time.monotonic() - started < 5
    assert made[0].terminated is True


@pytest.mark.asyncio
async def test_verify_has_its_own_quota(monkeypatch):
    from app.core import submit_limits

    monkeypatch.setattr(settings, "submit_verify_limit", 2)
    monkeypatch.setattr(settings, "submit_task_limit", 100)

    async def fake_count(key, window):
        return 2

    incremented: list[str] = []

    async def fake_hit(key, window):
        incremented.append(key)

    monkeypatch.setattr(submit_limits, "rate_limit_sliding_count", fake_count)
    monkeypatch.setattr(submit_limits, "rate_limit_sliding_hit", fake_hit)

    with pytest.raises(HTTPException) as exc:
        await check_submit_quota("user-1", "verify")
    assert exc.value.status_code == 429
    assert "项目验证" in exc.value.detail

    # 任务额度不受验证额度影响
    async def zero_count(key, window):
        return 0

    monkeypatch.setattr(submit_limits, "rate_limit_sliding_count", zero_count)
    await check_submit_quota("user-1", "task")
    assert incremented == ["submit:task:user-1"]


@pytest.mark.asyncio
async def test_manual_verify_is_serialized_and_releases_lock(monkeypatch, tmp_path):
    """同一个项目的并发验证请求：第二个直接 409，不影响第一个收尾。"""
    project = SimpleNamespace(
        id="proj-1", name="p", description="", files=[], file_count=0,
        total_size=0, created_at=None, status="ready", status_detail={}, verify={},
    )

    async def fake_quota(user_id, action):
        assert action == "verify"

    async def fake_owned(db, project_id, user, perm="read", action=None):
        return project

    calls: list[str] = []

    async def fake_acquire(key, ttl_seconds=0, retry_times=0):
        calls.append(key)
        return "token-1" if len(calls) == 1 else None

    async def fake_release(key, token):
        calls.append(f"released:{token}")

    async def fake_verify(root, **kwargs):
        return SimpleNamespace(
            ok=True, verified=True, degraded=[], stages=[],
            summary=lambda: "编译验证通过",
            to_dict=lambda: {"ok": True},
        )

    class FakeDB:
        async def execute(self, *args, **kwargs):
            return SimpleNamespace(first=lambda: None)

        async def commit(self):
            pass

        async def refresh(self, obj):
            pass

    monkeypatch.setattr(projects_mod, "require_user", lambda request: {"id": "u1"})
    monkeypatch.setattr(projects_mod, "_get_owned_project", fake_owned)
    monkeypatch.setattr(projects_mod, "check_submit_quota", fake_quota)
    monkeypatch.setattr(projects_mod, "acquire_lock", fake_acquire)
    monkeypatch.setattr(projects_mod, "release_lock", fake_release)
    # 端点内部是 `from app.core.sandbox import verify_project`，要打在源模块上
    monkeypatch.setattr(sandbox_mod.verify, "verify_project", fake_verify)
    monkeypatch.setattr(projects_mod, "PROJECTS_DIR", tmp_path)
    (tmp_path / "proj-1").mkdir()

    first = await projects_mod.verify_project_endpoint("proj-1", object(), FakeDB())
    assert first["status"] == "ready"
    with pytest.raises(HTTPException) as exc:
        await projects_mod.verify_project_endpoint("proj-1", object(), FakeDB())
    assert exc.value.status_code == 409
    assert calls == ["project:verify:proj-1", "released:token-1", "project:verify:proj-1"]
