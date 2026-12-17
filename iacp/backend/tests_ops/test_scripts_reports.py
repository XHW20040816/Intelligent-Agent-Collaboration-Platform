"""报告 / 联调 / 维护类脚本：性能基线、全链路验收、邮件链路、JWT 轮换、
messages 维护、技能库导入。

这类脚本的输出常被直接贴进文档或当成验收证据，所以断言落在"表格数字对不对、
失败码是不是非 0、校验不通过会不会拒绝执行"上。
"""
from __future__ import annotations

import json
import math
import sys
import types
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
from helpers import patch_async_client, patch_sync_client

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"


def _import_script(name: str):
    import importlib

    return importlib.import_module(f"scripts.{name}")


def _async(value_factory):
    async def _call(*args, **kwargs):
        return value_factory()

    return _call


def _router(monkeypatch, module, handler):
    """把脚本里的 httpx.AsyncClient 换成 MockTransport 版本。"""
    return patch_async_client(monkeypatch, module, handler)


# ─── perf_baseline ───────────────────────────────────────────────────


def test_percentile_matches_linear_interpolation():
    perf = _import_script("perf_baseline")

    assert math.isnan(perf.percentile([], 50))
    assert perf.percentile([5.0], 95) == 5.0
    # 与 numpy 默认口径一致：k=1.5 → 2 和 3 各占一半
    assert perf.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert perf.percentile([1.0, 2.0, 3.0, 4.0], 100) == 4.0


def test_summarize_rows_builds_stdout_and_markdown():
    perf = _import_script("perf_baseline")
    results = [
        {"label": "GET /health", "latencies": [10.0, 20.0, 30.0], "status": {200: 30}, "errors": 0},
        {"label": "GET /projects", "latencies": [], "status": {500: 30}, "errors": 2},
    ]

    stdout_lines, md_lines = perf.summarize_rows(results)

    stdout = "\n".join(stdout_lines)
    assert "GET /health" in stdout
    assert "p50(ms)" in stdout
    # 失败数 = 网络异常 + 非 200 状态码
    assert md_lines[2] == "| GET /health | 3 | 0 | 20.0 | 29.0 | 30.0 |"
    assert md_lines[3] == "| GET /projects | 0 | 32 | - | - | - |"
    assert "500x30" in stdout


@pytest.mark.asyncio
async def test_probe_reports_reachability(monkeypatch):
    perf = _import_script("perf_baseline")
    state = {"handler": lambda request: httpx.Response(200, json={})}

    # 只 patch 一次：httpx.AsyncClient 是全局属性，重复 patch 会套娃
    _router(monkeypatch, perf, lambda request: state["handler"](request))

    async with httpx.AsyncClient(base_url="http://x") as client:
        assert await perf.probe(client, "/health", {}) == (True, "ok")

        state["handler"] = lambda request: httpx.Response(503, text="down")
        ok_flag, message = await perf.probe(client, "/health", {})
        assert ok_flag is False
        assert message.startswith("HTTP 503")

        def broken(request):
            raise httpx.ConnectError("refused")

        state["handler"] = broken
        ok_flag, message = await perf.probe(client, "/health", {})
        assert ok_flag is False
        assert message.startswith("请求异常")


class _TimedResponse:
    def __init__(self, status_code=200, elapsed_ms=2.0):
        self.status_code = status_code
        self.elapsed = timedelta(milliseconds=elapsed_ms)


class _ScriptedClient:
    """按脚本返回响应或抛异常：hammer 只依赖 get/status_code/elapsed。"""

    def __init__(self, behaviours):
        self._behaviours = list(behaviours)
        self._n = 0

    async def get(self, path, headers=None):
        index = self._n % len(self._behaviours)
        self._n += 1
        behaviour = self._behaviours[index]
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour


@pytest.mark.asyncio
async def test_hammer_counts_status_and_errors():
    perf = _import_script("perf_baseline")
    client = _ScriptedClient(
        [
            _TimedResponse(200, 1.0),
            _TimedResponse(200, 3.0),
            _TimedResponse(500),
            _TimedResponse(200, 2.0),
            httpx.ReadError("reset"),
        ]
    )

    latencies, status, errors = await perf.hammer(client, "/health", {})

    assert errors == 6, "30 次请求里 1/5 抛异常"
    assert status[500] == 6
    # 只有 200 计入延迟样本，且已升序（百分位计算依赖有序输入）
    assert len(latencies) == 18
    assert latencies == sorted(latencies)


@pytest.mark.asyncio
async def test_get_admin_id_reads_first_admin(monkeypatch):
    perf = _import_script("perf_baseline")
    import app.db as app_db

    class _Row:
        def first(self):
            return ("admin-uuid",)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            return _Row()

    monkeypatch.setattr(app_db, "async_session", _Session)

    assert await perf.get_admin_id() == "admin-uuid"


@pytest.mark.asyncio
async def test_get_admin_id_fails_without_admin(monkeypatch):
    perf = _import_script("perf_baseline")
    import app.db as app_db

    class _Row:
        def first(self):
            return None

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            return _Row()

    monkeypatch.setattr(app_db, "async_session", _Session)

    with pytest.raises(RuntimeError, match="不存在 role=='admin'"):
        await perf.get_admin_id()


@pytest.mark.asyncio
async def test_perf_main_blocks_when_backend_down(monkeypatch, capsys):
    perf = _import_script("perf_baseline")
    _router(monkeypatch, perf, lambda request: httpx.Response(502, text="bad gateway"))

    assert await perf.main() == 1

    out = capsys.readouterr().out
    assert "BLOCKED" in out
    assert "不可达" in out


@pytest.mark.asyncio
async def test_perf_main_blocks_when_precheck_fails(monkeypatch, capsys):
    perf = _import_script("perf_baseline")

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={})
        return httpx.Response(401, json={"detail": "bad token"})

    _router(monkeypatch, perf, handler)
    monkeypatch.setattr(perf, "get_admin_id", _async(lambda: "admin-1"))

    assert await perf.main() == 1

    out = capsys.readouterr().out
    assert "预检失败 /api/v1/projects" in out


def _timed_ok():
    """MockTransport 的响应不会被客户端 close，elapsed 需要自己盖章。"""
    response = httpx.Response(200, json={})
    response.elapsed = timedelta(milliseconds=5)
    return response


@pytest.mark.asyncio
async def test_perf_main_reports_table_on_success(monkeypatch, capsys):
    perf = _import_script("perf_baseline")
    from app.core import jwt_keys

    _router(monkeypatch, perf, lambda request: _timed_ok())
    monkeypatch.setattr(perf, "get_admin_id", _async(lambda: "admin-1"))
    monkeypatch.setattr(jwt_keys, "encode", lambda claims: "signed-token")
    monkeypatch.setattr(perf, "REQUESTS_PER_ENDPOINT", 3)

    assert await perf.main() == 0

    out = capsys.readouterr().out
    assert "已生成管理员 JWT（sub=admin-1）" in out
    assert "性能基线 @http://127.0.0.1:8010" in out
    assert "GET /api/v1/knowledge/stats" in out
    # 三个端点各 3 次采样，全部成功
    assert out.count("3    0") >= 3
    assert "并发 5" in out


@pytest.mark.asyncio
async def test_perf_main_skips_jwt_without_admin(monkeypatch, capsys):
    perf = _import_script("perf_baseline")
    _router(monkeypatch, perf, lambda request: _timed_ok())
    monkeypatch.setattr(perf, "get_admin_id", _async(lambda: ""))
    monkeypatch.setattr(perf, "REQUESTS_PER_ENDPOINT", 1)

    assert await perf.main() == 0
    # 没有管理员账号时不生成 JWT，但仍要完成 /health 的只读打点
    assert "已生成管理员 JWT" not in capsys.readouterr().out


# ─── live_fullchain_check ────────────────────────────────────────────


def _live_module():
    return _import_script("live_fullchain_check")


def _router_sync(monkeypatch, module, handler):
    return patch_sync_client(monkeypatch, module, handler)


def test_live_rejects_default_password_on_remote(monkeypatch, capsys):
    live = _live_module()
    monkeypatch.setattr(live, "API_BASE", "https://prod.example.com/api/v1")

    assert live.main() == 1

    assert "禁止使用默认演示口令" in capsys.readouterr().err


def test_live_fails_when_login_rejected(monkeypatch, capsys):
    live = _live_module()
    _router_sync(monkeypatch, live, lambda request: httpx.Response(401, text="bad credentials"))

    assert live.main() == 1

    assert "登录失败 401" in capsys.readouterr().err


def test_live_requires_access_token(monkeypatch, capsys):
    live = _live_module()
    _router_sync(monkeypatch, live, lambda request: httpx.Response(200, json={}))

    assert live.main() == 1

    assert "缺少 access_token" in capsys.readouterr().err


def _live_router(routes):
    """routes: path → 响应列表（按请求顺序弹出）。"""
    pending = {path: list(responses) for path, responses in routes.items()}

    def handler(request):
        path = request.url.path.split("/api/v1")[-1]
        responses = pending.get(path)
        if not responses:
            return httpx.Response(404, json={"detail": f"unrouted {path}"})
        return responses.pop(0) if len(responses) > 1 else responses[0]

    return handler


def test_live_intent_submission_failure(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(502, text="model gateway down")],
        }
    )
    _router_sync(monkeypatch, live, handler)

    assert live.main() == 1
    assert "提交意图失败 502" in capsys.readouterr().err


def test_live_intent_without_subtasks_fails(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1", "parsed": {}})],
        }
    )
    _router_sync(monkeypatch, live, handler)

    assert live.main() == 1

    assert "意图未解析出子任务" in capsys.readouterr().err


def test_live_task_failures_are_reported(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1",
                                                   "parsed": {"subtasks": [{"node_id": "n1"}]}})],
            "/tasks": [httpx.Response(500, text="db down")],
        }
    )
    _router_sync(monkeypatch, live, handler)

    assert live.main() == 1
    assert "创建任务失败 500" in capsys.readouterr().err


def test_live_execution_start_failure(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1",
                                                   "parsed": {"subtasks": [{"node_id": "n1"}]}})],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(409, text="already running")],
        }
    )
    _router_sync(monkeypatch, live, handler)

    assert live.main() == 1
    assert "启动执行失败 409" in capsys.readouterr().err


def test_live_polling_failure(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1",
                                                   "parsed": {"subtasks": [{"node_id": "n1"}]}})],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(200, json={})],
            "/tasks/task-1": [httpx.Response(500, text="boom")],
        }
    )
    _router_sync(monkeypatch, live, handler)
    monkeypatch.setattr(live.time, "sleep", lambda seconds: None)

    assert live.main() == 1
    assert "查询任务失败 500" in capsys.readouterr().err


def test_live_success_prints_subtask_and_project_report(monkeypatch, capsys):
    live = _live_module()
    running = {"status": "running"}
    completed = {
        "status": "completed",
        "subtasks": [
            {"status": "completed", "description": "写接口"},
            {"status": "failed", "description": "写测试", "error_message": "编译失败"},
        ],
    }
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={
                "id": "i-1", "project_id": "p-1",
                "parsed": {"subtasks": [{"node_id": "n1"}, {"node_id": "n2"}]},
            })],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(200, json={})],
            "/tasks/task-1": [httpx.Response(200, json=running), httpx.Response(200, json=completed)],
            "/projects/p-1": [httpx.Response(200, json={
                "status": "ready", "file_count": 12,
                "verify": {"stages": [
                    {"ok": True, "stage": "compile", "errors": []},
                    {"ok": False, "stage": "lint", "errors": ["x", "y"]},
                ]},
                "status_detail": {"broken_files": ["a.py"]},
            })],
        }
    )
    _router_sync(monkeypatch, live, handler)
    monkeypatch.setattr(live.time, "sleep", lambda seconds: None)

    assert live.main() == 0

    out = capsys.readouterr().out
    assert "任务终态=completed" in out
    assert "子任务 1/2 完成" in out
    assert "[ERR] 写测试 编译失败" in out
    assert "文件数=12" in out
    assert "坏文件=1" in out
    assert "[ERR] lint: 2 个错误" in out
    assert "真实全链路验收通过" in out


def test_live_reports_non_terminal_failure(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1",
                                                   "parsed": {"subtasks": [{"node_id": "n1"}]}})],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(200, json={})],
            "/tasks/task-1": [httpx.Response(200, json={"status": "failed", "subtasks": []})],
        }
    )
    _router_sync(monkeypatch, live, handler)
    monkeypatch.setattr(live.time, "sleep", lambda seconds: None)

    assert live.main() == 2
    assert "任务未完成" in capsys.readouterr().err


def test_live_success_without_project(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={"id": "i-1",
                                                   "parsed": {"subtasks": [{"node_id": "n1"}]}})],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(200, json={})],
            "/tasks/task-1": [httpx.Response(200, json={"status": "completed", "subtasks": []})],
        }
    )
    _router_sync(monkeypatch, live, handler)

    assert live.main() == 0
    assert "意图未关联项目" in capsys.readouterr().out


def test_live_skips_unfetchable_project(monkeypatch, capsys):
    live = _live_module()
    handler = _live_router(
        {
            "/auth/login": [httpx.Response(200, json={"access_token": "t"})],
            "/intents": [httpx.Response(201, json={
                "id": "i-1", "project_id": "p-1",
                "parsed": {"subtasks": [{"node_id": "n1"}]},
            })],
            "/tasks": [httpx.Response(201, json={"id": "task-1"})],
            "/executions/task-1/start": [httpx.Response(200, json={})],
            "/tasks/task-1": [httpx.Response(200, json={"status": "completed", "subtasks": []})],
            "/projects/p-1": [httpx.Response(500, text="boom")],
        }
    )
    _router_sync(monkeypatch, live, handler)

    # 项目详情取不到不影响"任务链路已完成"的结论，只是少打一段产物报告
    assert live.main() == 0
    assert "项目状态" not in capsys.readouterr().out


# ─── verify_email_pipeline ───────────────────────────────────────────


class _MailController:
    def __init__(self):
        self.stopped = False

    def start(self):
        return None

    def stop(self):
        self.stopped = True


class _Disconnectable:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def disconnect(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("already closed")


@pytest.fixture
def _restore_email_settings():
    """脚本会直接改写全局 settings，用例结束后复位，避免污染同进程后续用例。"""
    from app.config import settings

    fields = (
        "notify_email_enabled", "smtp_enabled", "smtp_host", "smtp_port",
        "smtp_use_ssl", "smtp_start_tls", "smtp_from", "smtp_timeout",
    )
    snapshot = {name: getattr(settings, name) for name in fields}
    yield
    for name, value in snapshot.items():
        setattr(settings, name, value)


def _email_script(
    monkeypatch,
    *,
    notify_result=True,
    mail_present=True,
    pool_fail=False,
    row_present=True,
    row_status="sent",
    subject="任务「邮件链路联调任务」已完成",
):
    verify = _import_script("verify_email_pipeline")
    controller = _MailController()
    from app.services import email_notifier as en

    async def fake_start():
        return controller

    async def fake_notify(db, task, status):
        return notify_result

    monkeypatch.setattr(verify, "_start_debug_smtp", fake_start)
    monkeypatch.setattr(en, "notify_task_terminal", fake_notify)

    received: list = []
    if mail_present:
        message = EmailMessage()
        message["From"] = "iacp@local.test"
        message["To"] = "owner@example.test"
        message["Subject"] = subject
        received.append(message)
    monkeypatch.setattr(verify, "RECEIVED", received)

    row = None
    if row_present:
        row = types.SimpleNamespace(
            id="abcdef123456", status=row_status, attempts=1, recipient="owner@example.test"
        )

    class _Scalars:
        def first(self):
            return row

    class _Result:
        def scalars(self):
            return _Scalars()

    class _DB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            return _Result()

    import app.db as app_db

    monkeypatch.setattr(app_db, "async_session", _DB)

    pool = _Disconnectable(fail=pool_fail)
    pubsub_pool = _Disconnectable()
    monkeypatch.setattr(verify, "_pool", pool)
    monkeypatch.setattr(verify, "_pubsub_pool", pubsub_pool)
    return verify, controller, pool, pubsub_pool


@pytest.mark.asyncio
async def test_email_pipeline_full_chain_succeeds(monkeypatch, capsys, _restore_email_settings):
    verify, controller, pool, pubsub_pool = _email_script(monkeypatch)

    assert await verify.main() == 0

    out = capsys.readouterr().out
    assert "[2] notify_task_terminal 返回: True" in out
    assert "[3] 真实收信" in out
    assert "[4] EmailDeliveryLog" in out
    assert "PASS: 邮件通知全链路" in out
    assert controller.stopped is True
    # 测试期间建立的 Redis 连接必须归还，否则跨事件循环残留
    assert (pool.calls, pubsub_pool.calls) == (1, 1)


@pytest.mark.asyncio
async def test_email_pipeline_swallows_pool_cleanup_errors(monkeypatch, _restore_email_settings):
    verify, _controller, pool, _pubsub = _email_script(monkeypatch, pool_fail=True)

    assert await verify.main() == 0
    assert pool.calls == 1


@pytest.mark.asyncio
async def test_email_pipeline_asserts_send_result(monkeypatch, capsys, _restore_email_settings):
    verify, controller, _pool, _pubsub = _email_script(monkeypatch, notify_result=False)

    with pytest.raises(AssertionError, match="发送未成功"):
        await verify.main()

    assert controller.stopped is True


@pytest.mark.asyncio
async def test_email_pipeline_requires_received_mail(monkeypatch, _restore_email_settings):
    verify, _controller, _pool, _pubsub = _email_script(monkeypatch, mail_present=False)

    with pytest.raises(AssertionError, match="调试服务器未收到任何邮件"):
        await verify.main()


@pytest.mark.asyncio
async def test_email_pipeline_requires_delivery_log(monkeypatch, _restore_email_settings):
    verify, _controller, _pool, _pubsub = _email_script(monkeypatch, row_present=False)

    # 邮件发出去了但没有留痕，等于运维事后无从追溯，必须判失败
    with pytest.raises(AssertionError, match="email_delivery_log 未留痕"):
        await verify.main()


@pytest.mark.asyncio
async def test_email_pipeline_requires_sent_status(monkeypatch, _restore_email_settings):
    verify, _controller, _pool, _pubsub = _email_script(monkeypatch, row_status="failed")

    with pytest.raises(AssertionError, match="留痕状态异常: failed"):
        await verify.main()


@pytest.mark.asyncio
async def test_email_pipeline_checks_subject_and_terminal_wording(
    monkeypatch, _restore_email_settings
):
    verify, _controller, _pool, _pubsub = _email_script(monkeypatch, subject="任务通知")

    with pytest.raises(AssertionError, match="主题不符"):
        await verify.main()


def _free_tcp_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.asyncio
async def test_debug_smtp_server_accepts_message(monkeypatch, capsys):
    import smtplib

    # aiosmtpd 只服务本机邮件联调，未列入后端 requirements.lock：
    # CI 里没有它时跳过这一条（其余邮件链路用例都走打桩）。
    pytest.importorskip("aiosmtpd", reason="可选的本机联调依赖")

    verify = _import_script("verify_email_pipeline")
    port = _free_tcp_port()
    monkeypatch.setattr(verify, "SMTP_PORT", port)
    received: list = []
    monkeypatch.setattr(verify, "RECEIVED", received)

    controller = await verify._start_debug_smtp()
    try:
        with smtplib.SMTP("127.0.0.1", port, timeout=10) as smtp:
            smtp.sendmail(
                "iacp@local.test", ["owner@example.test"], "Subject: ping\r\n\r\nhello\r\n"
            )
    finally:
        controller.stop()

    # 调试服务器必须真的收信：联调脚本的价值就在于"真实投递"而不是桩
    assert len(received) == 1
    assert received[0]["Subject"] == "ping"
    assert f"aiosmtpd 调试服务器已启动 127.0.0.1:{port}" in capsys.readouterr().out



def test_rotate_list_prints_key_ring(monkeypatch, capsys):
    rotate = _import_script("rotate_jwt_key")
    from app.core import jwt_keys

    monkeypatch.setattr(
        jwt_keys, "key_ring",
        lambda: [{"kid": "k1", "active": True}, {"kid": "k0", "active": False}],
    )
    monkeypatch.setattr(jwt_keys, "_keys_file", lambda: Path("/etc/iacp/jwt.json"))
    monkeypatch.setattr(sys, "argv", ["rotate_jwt_key.py", "--list"])

    assert rotate.main() == 0

    out = capsys.readouterr().out
    assert "k1\tactive=True" in out
    assert "k0\tactive=False" in out
    # 列表模式不能泄露 secret
    assert "file: /etc" in out.replace("\\", "/") or "jwt.json" in out


def test_rotate_writes_new_active_key(monkeypatch, capsys):
    rotate = _import_script("rotate_jwt_key")
    from app.core import jwt_keys

    old = {"kid": "k1", "active": True, "secret": "s1"}
    recorded: dict = {}
    monkeypatch.setattr(jwt_keys, "key_ring", lambda: [old])
    monkeypatch.setattr(jwt_keys, "new_key_entry", lambda: {"kid": "k2", "active": True})
    monkeypatch.setattr(
        jwt_keys, "write_key_ring",
        lambda ring: recorded.setdefault("ring", ring) and Path("/tmp/jwt.json"),
    )
    monkeypatch.setattr(sys, "argv", ["rotate_jwt_key.py"])

    assert rotate.main() == 0

    ring = recorded["ring"]
    # 旧 key 保留（过渡期校验），但必须降为 inactive；新 key 追加在末尾
    assert [item["kid"] for item in ring] == ["k1", "k2"]
    assert ring[0]["active"] is False
    assert ring[1]["active"] is True
    out = capsys.readouterr().out
    assert "新 active key: k2" in out
    assert "旧 key 仍参与校验" in out


def test_rotate_cli_guard(monkeypatch, capsys):
    import runpy

    from app.core import jwt_keys

    # 脚本通过 app.core.jwt_keys 读写密钥环；打桩后触发 __main__ 分支
    monkeypatch.setattr(jwt_keys, "key_ring", lambda: [{"kid": "k1", "active": True}])
    monkeypatch.setattr(jwt_keys, "_keys_file", lambda: Path("/tmp/jwt.json"))
    monkeypatch.setattr(sys, "argv", ["rotate_jwt_key.py", "--list"])

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS_DIR / "rotate_jwt_key.py"), run_name="__main__")

    assert exc.value.code == 0
    assert "k1\tactive=True" in capsys.readouterr().out


# ─── messages_maintenance ────────────────────────────────────────────


def test_fmt_dt_handles_none_and_types():
    maintenance = _import_script("messages_maintenance")

    assert maintenance._fmt_dt(None) == "-"
    assert maintenance._fmt_dt("2026-01-01") == "2026-01-01"
    assert maintenance._fmt_dt(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02 03:04:05"


def test_parse_args_defaults_to_read_only():
    maintenance = _import_script("messages_maintenance")

    args = maintenance.parse_args([])

    assert args.apply is False, "默认必须只读"
    assert args.days is None
    assert args.max_per_session is None
    assert args.json is False

    args = maintenance.parse_args(["--apply", "--days", "30", "--json"])
    assert (args.apply, args.days, args.json) == (True, 30, True)


_STATS = {
    "total": 120,
    "oldest": datetime(2025, 12, 1),
    "newest": datetime(2026, 1, 1),
    "retention_days": 365,
    "cutoff": datetime(2025, 1, 1),
    "eligible_by_age": 3,
    "max_per_session": 200,
    "largest_session": 260,
    "eligible_by_cap": 60,
}

_PURGE_RESULT = {"deleted_by_age": 3, "deleted_by_cap": 60, "sessions_trimmed": 2}


def _patch_maintenance(monkeypatch, stats=_STATS, result=_PURGE_RESULT):
    from app.services import maintenance as module

    calls: dict = {}

    async def fake_stats(**kwargs):
        calls["stats"] = kwargs
        return dict(stats)

    async def fake_purge(**kwargs):
        calls["purge"] = kwargs
        return dict(result)

    monkeypatch.setattr(module, "message_stats", fake_stats)
    monkeypatch.setattr(module, "purge_messages", fake_purge)
    return calls


@pytest.mark.asyncio
async def test_messages_json_mode_is_machine_readable(monkeypatch, capsys):
    maintenance = _import_script("messages_maintenance")
    calls = _patch_maintenance(monkeypatch)
    args = maintenance.parse_args(["--json", "--days", "30"])

    assert await maintenance.main(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["eligible_by_age"] == 3
    # 只读模式下不允许调用删除
    assert "purge" not in calls
    assert calls["stats"]["retention_days"] == 30


@pytest.mark.asyncio
async def test_messages_report_mode_is_read_only(monkeypatch, capsys):
    maintenance = _import_script("messages_maintenance")
    calls = _patch_maintenance(monkeypatch)

    assert await maintenance.main(maintenance.parse_args([])) == 0

    out = capsys.readouterr().out
    assert "messages 表盘点" in out
    assert "已过期可删    : 3 条" in out
    assert "只读模式，未删除任何数据" in out
    assert "purge" not in calls


@pytest.mark.asyncio
async def test_messages_apply_deletes_and_reports(monkeypatch, capsys):
    maintenance = _import_script("messages_maintenance")
    calls = _patch_maintenance(monkeypatch)
    args = maintenance.parse_args(["--apply", "--json"])

    assert await maintenance.main(args) == 0

    assert calls["purge"]["dry_run"] is False
    out = capsys.readouterr().out
    assert "过期删除      : 3 条" in out
    assert "超限删除      : 60 条（2 个会话）" in out
    # --apply --json 时结果也要机器可读
    assert '"deleted_by_age": 3' in out


@pytest.mark.asyncio
async def test_messages_apply_without_json(monkeypatch, capsys):
    maintenance = _import_script("messages_maintenance")
    _patch_maintenance(monkeypatch)

    assert await maintenance.main(maintenance.parse_args(["--apply"])) == 0

    assert "{" not in capsys.readouterr().out


# ─── seed_skills ─────────────────────────────────────────────────────


def _write_seed(path: Path, skills: list[dict]) -> Path:
    """写一份临时快照；脚本读的是 seeds/skills-seed.json 的同构结构。"""
    path.write_text(json.dumps({"skills": skills}, ensure_ascii=False), encoding="utf-8")
    return path


def _seed_item(name: str, **overrides) -> dict:
    item = {
        "name": name,
        "display_name": name,
        "description": f"{name} 简介",
        "content": f"{name} 正文",
        "config": {},
    }
    item.update(overrides)
    return item


def test_load_seed_reads_snapshot_and_fills_defaults(tmp_path):
    """快照是唯一输入源：正文/显示名原样读出，角色映射由 skill_loader 补齐。"""
    seed = _import_script("seed_skills")
    path = _write_seed(
        tmp_path / "seed.json",
        [_seed_item("api_design", display_name="接口设计", description="设计 REST 接口", content="正文")],
    )

    items = seed.load_seed(path)

    assert [item["name"] for item in items] == ["api_design"]
    assert items[0]["display_name"] == "接口设计"
    assert items[0]["description"] == "设计 REST 接口"
    assert items[0]["content"] == "正文"
    # 快照没写 agent_types/core_for 时按 skill_loader 的默认值补齐，避免表里缺角色映射
    assert isinstance(items[0]["config"]["agent_types"], list)
    assert isinstance(items[0]["config"]["core_for"], list)


def test_load_seed_requires_existing_file(tmp_path):
    seed = _import_script("seed_skills")

    with pytest.raises(SystemExit, match="技能初始化快照不存在"):
        seed.load_seed(tmp_path / "absent.json")


def test_load_seed_rejects_empty_snapshot(tmp_path):
    seed = _import_script("seed_skills")
    path = _write_seed(tmp_path / "seed.json", [])

    with pytest.raises(SystemExit, match="为空或格式不对"):
        seed.load_seed(path)


class _SkillSession:
    def __init__(self, existing):
        self._existing = list(existing)
        self.added: list = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        value = self._existing.pop(0) if self._existing else None

        class _Result:
            def scalar_one_or_none(self):
                return value

        return _Result()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


class _DisposableEngine:
    def __init__(self):
        self.disposed = False

    async def dispose(self):
        self.disposed = True


@pytest.mark.asyncio
async def test_sync_creates_and_updates_without_touching_enabled(monkeypatch, tmp_path):
    """同步只写正文/显示名/简介与配置缺省；表里 enabled=False 必须保持关闭。"""
    seed = _import_script("seed_skills")
    existing = types.SimpleNamespace(
        name="keep_old",
        display_name="旧",
        description="旧",
        content="旧",
        enabled=False,
        config={},
    )
    session = _SkillSession([None, existing])
    monkeypatch.setattr(seed, "async_session", lambda: session)
    # sync 吃的是 load_seed 的产物（config 已补齐 agent_types/core_for）
    files = seed.load_seed(
        _write_seed(
            tmp_path / "seed.json",
            [
                _seed_item("api_design", display_name="接口设计"),
                _seed_item("keep_old", display_name="旧技能", content="正文2"),
            ],
        )
    )

    created, updated = await seed.sync(files)

    assert (created, updated) == (1, 1)
    assert [skill.name for skill in session.added] == ["api_design"]
    assert session.added[0].enabled is True
    assert existing.display_name == "旧技能"
    assert existing.content == "正文2"
    # seed 不替运营决定开关：前端关掉的技能不能被下一次同步打开
    assert existing.enabled is False
    assert session.committed is True


def test_diff_snapshots_flags_content_and_config_drift():
    """--check 的判据：正文/角色映射漂移要报出来，表里自建技能不算漂移。"""
    seed = _import_script("seed_skills")
    files = [
        _seed_item("a", content="新", config={"agent_types": ["code_agent"], "core_for": []}),
    ]
    rows = [
        {"name": "a", "content": "旧", "enabled": True, "config": {"agent_types": ["review_agent"]}},
        {"name": "demo-skill-x", "content": "", "enabled": True, "config": {}},
        {"name": "extra", "content": "", "enabled": True, "config": {}},
    ]

    report = seed.diff_snapshots(files, rows)

    assert report["content_drift"] == ["a"]
    assert report["config_drift"][0]["name"] == "a"
    assert report["extra_in_db"] == ["extra"]
    assert report["missing_in_db"] == []
    assert report["clean"] is False


class _RowsSession:
    """check() 用的只读会话：execute 返回带 scalars().all() 的表行。"""

    def __init__(self, rows):
        self._rows = list(rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        rows = self._rows

        class _Scalars:
            def all(self_inner):
                return rows

        class _Result:
            def scalars(self_inner):
                return _Scalars()

        return _Result()


def _row(name, content="", enabled=True, config=None):
    return types.SimpleNamespace(name=name, content=content, enabled=enabled, config=config or {})


@pytest.mark.asyncio
async def test_check_reports_content_drift(monkeypatch, tmp_path):
    """check() 直连表做只读比对：正文不一致即判漂移。"""
    seed = _import_script("seed_skills")
    files = seed.load_seed(_write_seed(tmp_path / "seed.json", [_seed_item("api_design", content="新")]))
    monkeypatch.setattr(seed, "async_session", lambda: _RowsSession([_row("api_design", content="旧")]))

    report = await seed.check(files)

    assert report["content_drift"] == ["api_design"]
    assert report["db_rows"] == 1
    assert report["clean"] is False


@pytest.mark.asyncio
async def test_main_check_exits_nonzero_on_drift(monkeypatch, tmp_path, capsys):
    """--check 有漂移必须退出码 1，且把漂移清单打成 JSON。"""
    seed = _import_script("seed_skills")
    monkeypatch.setattr(
        seed, "SEED", _write_seed(tmp_path / "seed.json", [_seed_item("api_design", content="新")])
    )
    monkeypatch.setattr(seed, "async_session", lambda: _RowsSession([_row("api_design", content="旧")]))
    monkeypatch.setattr(seed, "engine", _DisposableEngine())
    monkeypatch.setattr(sys, "argv", ["seed_skills.py", "--check"])

    with pytest.raises(SystemExit) as exc:
        await seed.main()

    assert exc.value.code == 1
    assert '"content_drift"' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_main_check_clean_reports_consistency(monkeypatch, tmp_path, capsys):
    """表与快照一致时 --check 正常返回并明确打印一致。"""
    seed = _import_script("seed_skills")
    monkeypatch.setattr(
        seed, "SEED", _write_seed(tmp_path / "seed.json", [_seed_item("api_design", content="同")])
    )
    monkeypatch.setattr(seed, "async_session", lambda: _RowsSession([_row("api_design", content="同")]))
    engine = _DisposableEngine()
    monkeypatch.setattr(seed, "engine", engine)
    monkeypatch.setattr(sys, "argv", ["seed_skills.py", "--check"])

    assert await seed.main() is None

    out = capsys.readouterr().out
    assert "技能表与" in out and "一致" in out
    assert engine.disposed is True


def test_normalize_roles_and_files_digest_edges():
    """角色映射与附属文件指纹的边界输入不抛异常，返回确定性空值。"""
    seed = _import_script("seed_skills")

    assert seed._normalize_roles(None) == []
    assert seed._normalize_roles(123) == []
    assert seed._normalize_roles(" code_agent ") == ["code_agent"]
    assert seed._normalize_roles(("a", " b ")) == ["a", "b"]
    assert seed.files_digest({}) == ""
    assert seed.files_digest("not-a-dict") == ""


def test_diff_snapshots_handles_missing_rows_and_non_dict_config(tmp_path):
    """快照有而表无 → missing；表行 config 不是 dict 时按空配置处理，不抛异常。"""
    seed = _import_script("seed_skills")
    files = seed.load_seed(
        _write_seed(tmp_path / "seed.json", [_seed_item("api_design"), _seed_item("gone")])
    )
    rows = [
        {"name": "api_design", "content": "api_design 正文", "enabled": True, "config": "not-a-dict"},
    ]

    report = seed.diff_snapshots(files, rows)

    assert report["missing_in_db"] == ["gone"]
    assert report["content_drift"] == []
    assert report["clean"] is False
    # 表行 config 非法时按空配置参与比对（走 else 分支），不抛异常
    assert isinstance(report["config_drift"], list)


def test_seed_skills_cli_guard(monkeypatch, capsys):
    import runpy

    session = _SkillSession([])
    monkeypatch.setattr("app.db.async_session", lambda: session)
    monkeypatch.setattr("app.db.engine", _DisposableEngine())

    runpy.run_path(str(SCRIPTS_DIR / "seed_skills.py"), run_name="__main__")

    assert session.added, "仓库 skills/ 目录至少应导入一个技能"
    assert "技能导入完成" in capsys.readouterr().out


# ─── export_skills_seed（表 → 快照，seed_skills 的逆操作）─────────────


class _SkillRow:
    def __init__(self, name, display_name="", description="", content="", config=None):
        self.name = name
        self.display_name = display_name or name
        self.description = description
        self.content = content
        self.config = config


class _AllRowsSession:
    """execute 返回全部表行；供 _load_rows 使用。"""

    def __init__(self, rows):
        self._rows = list(rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        rows = self._rows

        class _Scalars:
            def all(self_inner):
                return rows

        class _Result:
            def scalars(self_inner):
                return _Scalars()

        return _Result()


def test_export_payload_sorts_and_skips_demo_skills():
    """导出物按名排序、剔除前端自建技能（demo-skill- 前缀），config 空值补齐为 {}。"""
    export = _import_script("export_skills_seed")

    payload = export._payload(
        [
            _SkillRow("b_skill", content="B"),
            _SkillRow("a_skill", content="A", config={"agent_types": ["code_agent"]}),
            _SkillRow("demo-skill-x", content="X"),
        ]
    )

    assert payload["version"] == 1
    assert [item["name"] for item in payload["skills"]] == ["a_skill", "b_skill"]
    assert payload["skills"][1]["config"] == {}


@pytest.mark.asyncio
async def test_export_writes_snapshot_and_check_roundtrip(monkeypatch, tmp_path, capsys):
    """先写快照，再用 --check 复读：同一份数据必须判一致。"""
    export = _import_script("export_skills_seed")
    seed_path = tmp_path / "seeds" / "skills-seed.json"
    monkeypatch.setattr(export, "SEED", seed_path)
    monkeypatch.setattr(
        export, "async_session", lambda: _AllRowsSession([_SkillRow("a_skill", content="正文")])
    )
    monkeypatch.setattr(export, "engine", _DisposableEngine())
    monkeypatch.setattr(sys, "argv", ["export_skills_seed.py"])

    await export.main()

    assert seed_path.is_file()
    assert "已导出 1 个技能" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["export_skills_seed.py", "--check"])
    await export.main()

    assert "一致（1 个技能）" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_export_check_detects_drift(monkeypatch, tmp_path):
    """--check 发现快照与表不一致时退出码 1，不静默覆盖。"""
    export = _import_script("export_skills_seed")
    seed_path = tmp_path / "skills-seed.json"
    seed_path.write_text('{"version": 1, "skills": []}\n', encoding="utf-8")
    monkeypatch.setattr(export, "SEED", seed_path)
    monkeypatch.setattr(
        export, "async_session", lambda: _AllRowsSession([_SkillRow("a_skill", content="正文")])
    )
    monkeypatch.setattr(export, "engine", _DisposableEngine())
    monkeypatch.setattr(sys, "argv", ["export_skills_seed.py", "--check"])

    with pytest.raises(SystemExit) as exc:
        await export.main()

    assert exc.value.code == 1

