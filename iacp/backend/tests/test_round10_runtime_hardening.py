"""第 10 轮：运行时韧性修复的回归测试。

覆盖点：
1. 数据库连接池显式配置（pre_ping / recycle / 超时）
2. 多 worker 判定不能只依赖 WEB_CONCURRENCY 环境变量
3. 孤儿任务用心跳判定，且 Redis 不可用时不误杀
4. 执行期心跳续期 + 清洗
5. 取消竞态：子任务起始状态必须用条件更新，不能覆盖 cancelled
6. WebSocket 空闲连接回收（应用层 ping + 读超时）
7. 热路径外键索引
"""
import asyncio
import inspect
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

# ─── 1. 连接池 ────────────────────────────────────────────────────────

def test_db_engine_uses_sane_pool_settings(monkeypatch):
    """网络型数据库必须配置 pre_ping / recycle / pool_timeout。

    云数据库会掐掉空闲连接；没有 pre_ping 时，空闲一段时间后的第一个
    请求会直接 500。
    """
    from app.db import _build_engine_kwargs

    monkeypatch.setenv("DB_POOL_SIZE", "6")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "4")
    monkeypatch.setenv("DB_POOL_RECYCLE", "900")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "15")

    kwargs = _build_engine_kwargs("postgresql+asyncpg://u:p@localhost:5432/db")
    assert kwargs["pool_size"] == 6
    assert kwargs["max_overflow"] == 4
    assert kwargs["pool_recycle"] == 900
    assert kwargs["pool_timeout"] == 15
    assert kwargs["pool_pre_ping"] is True
    assert kwargs["echo"] is False


def test_db_engine_skips_pool_args_for_sqlite():
    """SQLite 不支持 pool_size，传了会直接启动失败。"""
    from app.db import _build_engine_kwargs

    assert _build_engine_kwargs("sqlite+aiosqlite:///./t.db") == {"echo": False}


# ─── 2/3. worker 注册表与孤儿回收 ─────────────────────────────────────

class _FakeScan:
    def __init__(self, keys):
        self._keys = keys

    def __aiter__(self):
        async def gen():
            for k in self._keys:
                yield k
        return gen()


class _FakeRedis:
    def __init__(self, keys):
        self.keys = keys
        self.written = {}

    async def set(self, key, value, ex=None):
        self.written[key] = (value, ex)
        return True

    def scan_iter(self, match=None, count=None):
        return _FakeScan(self.keys)


def test_worker_count_falls_back_to_registry(monkeypatch):
    """`uvicorn --workers 4` 不会注入 WEB_CONCURRENCY。

    只靠环境变量会把多进程误判为单进程，从而启用进程内锁/限流/取消写标记，
    多个进程会各跑一遍同一任务。注册表探测必须能把判定纠正回来。
    """
    from app.core import redis_client as rc

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    monkeypatch.delenv("GUNICORN_WORKERS", raising=False)
    monkeypatch.setattr(rc, "_runtime_worker_count", 1)

    fake = _FakeRedis(["iacp:worker:111", "iacp:worker:222", "iacp:worker:333"])

    async def _get_redis():
        return fake

    monkeypatch.setattr(rc, "get_redis", _get_redis)

    count = asyncio.run(rc.refresh_worker_registry())
    assert count == 3
    assert rc.get_effective_worker_count() == 3
    # 自身也完成注册（带 TTL，避免崩溃后永久残留）
    own = fake.written.get(f"iacp:worker:{os.getpid()}")
    assert own is not None and own[1] and own[1] > 0

    monkeypatch.setattr(rc, "_runtime_worker_count", 1)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, stmt):
        return _FakeResult(self.rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _running_task(task_id: str, idle_seconds: int = 600):
    return SimpleNamespace(
        id=task_id,
        status="running",
        updated_at=datetime.now(timezone.utc).replace(tzinfo=None)
        - timedelta(seconds=idle_seconds),
    )


def test_orphan_recovery_uses_heartbeat_and_never_guesses(monkeypatch):
    """心跳 False 才回收；True（存活）/None（Redis 不可用）都必须跳过。"""
    from app import main

    task_a = _running_task("t-dead")
    task_b = _running_task("t-alive")
    task_c = _running_task("t-unknown")

    monkeypatch.setattr(
        main, "async_session", lambda: _FakeSession([task_a, task_b, task_c])
    )

    heartbeats = {"t-dead": False, "t-alive": True, "t-unknown": None}

    async def fake_alive(task_id):
        return heartbeats[task_id]

    requeued = []

    async def fake_requeue(task_id):
        requeued.append(task_id)
        return True

    monkeypatch.setattr(main, "task_heartbeat_alive", fake_alive)
    monkeypatch.setattr(main, "_requeue_or_fail_orphan", fake_requeue)

    recovered = asyncio.run(main.recover_orphan_tasks(min_idle_seconds=60))
    assert recovered == 1
    assert requeued == ["t-dead"]


def test_orphan_recovery_skips_freshly_started_task(monkeypatch):
    """刚进入 running 的任务还没写心跳，不能被当成孤儿。"""
    from app import main

    monkeypatch.setattr(
        main, "async_session", lambda: _FakeSession([_running_task("t-new", 5)])
    )

    async def fake_alive(task_id):
        return False

    async def should_not_requeue(task_id):
        raise AssertionError("刚启动的任务不应被回收")

    monkeypatch.setattr(main, "task_heartbeat_alive", fake_alive)
    monkeypatch.setattr(main, "_requeue_or_fail_orphan", should_not_requeue)

    assert asyncio.run(main.recover_orphan_tasks(min_idle_seconds=60)) == 0


# ─── 4. 执行期心跳 ───────────────────────────────────────────────────

def test_run_with_cancel_renews_heartbeat(monkeypatch):
    """子任务执行期必须续期心跳，否则看门狗会误杀长任务。"""
    from app.core import execution_engine as ee

    touches = []

    async def fake_touch(task_id, ttl_seconds=120):
        touches.append(task_id)
        return True

    async def fake_check(task_id):
        return False

    monkeypatch.setattr(ee, "touch_task_heartbeat", fake_touch)
    monkeypatch.setattr(ee, "check_cancellation", fake_check)

    async def work():
        await asyncio.sleep(0.15)
        return "done"

    result = asyncio.run(ee._run_with_cancel(work(), "task-1", poll_interval=0.05))
    assert result == "done"
    assert touches.count("task-1") >= 1


def test_task_heartbeat_cleared_after_execution():
    """任务结束后必须清掉心跳，避免遗留 key 让看门狗永远认为它活着。"""
    from app.core import execution_engine as ee

    src = inspect.getsource(ee.execute_task)
    assert "touch_task_heartbeat" in src
    assert "clear_task_heartbeat" in src


# ─── 5. 取消竞态 ─────────────────────────────────────────────────────

def test_subtask_start_uses_conditional_update():
    """waiting→running 必须是条件更新。

    取消端点用独立 session/进程写入 cancelled，无条件 ORM 赋值会把它覆盖回
    running，最终子任务变成 completed，用户看到"取消了但还在跑完"。
    """
    from app.core import execution_engine as ee

    src = inspect.getsource(ee._execute_subtask)
    assert "update(SubTask)" in src
    assert 'SubTask.status.in_(("pending", "waiting"))' in src
    assert "started.rowcount == 0" in src


# ─── 6. WebSocket 回收 ───────────────────────────────────────────────

def test_websocket_has_idle_timeout_and_ping():
    from app.api.v1 import websocket as ws

    src = inspect.getsource(ws.websocket_status)
    assert "_WS_IDLE_TIMEOUT" in src
    assert '{"type": "ping"}' in src
    # 保活协程也要被纳入取消集合，否则断连后泄漏
    assert "keepalive" in src


def test_websocket_sends_ping_and_closes_idle_connection(monkeypatch):
    """服务端必须真的下发 ping，并在客户端长期无响应后关闭连接。

    半开连接（休眠/网络切换）收不到 FIN，不主动回收会永久占用
    两个 Redis 订阅连接。
    """
    from starlette.testclient import TestClient

    from app.api.v1 import websocket as ws
    from app.main import app

    async def fake_user(token):
        return {"id": "u-1", "role": "user", "username": "tester"}

    async def empty_channel(channel):
        if False:  # 空异步生成器
            yield {}

    async def empty_snapshot(user):
        return []

    monkeypatch.setattr(ws, "_ws_user", fake_user)
    monkeypatch.setattr(ws, "subscribe_channel", empty_channel)
    monkeypatch.setattr(ws, "_ws_snapshot", empty_snapshot)
    monkeypatch.setattr(ws, "_WS_PING_INTERVAL", 0.05)
    monkeypatch.setattr(ws, "_WS_IDLE_TIMEOUT", 0.2)

    client = TestClient(app)
    with client.websocket_connect("/api/v1/ws") as sock:
        # 连接建立先下发任务快照（双档对齐），随后才是保活 ping
        assert sock.receive_json() == {"type": "snapshot", "tasks": []}
        assert sock.receive_json() == {"type": "ping"}
        # 客户端一直不回 pong → 超过空闲超时后服务端必须关闭连接
        closed = False
        try:
            for _ in range(30):
                sock.receive_json()
        except Exception:
            closed = True
        assert closed, "空闲连接未被服务端回收"



# ─── 7. 索引 ─────────────────────────────────────────────────────────

def test_hot_path_indexes_declared():
    from app.models.message import Message
    from app.models.task import SubTask, Task

    assert Task.__table__.c.intent_id.index is True
    assert SubTask.__table__.c.task_id.index is True
    assert Message.__table__.c.session_id.index is True


def test_index_migration_covers_all_three():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "versions"
        / "c3d4e5f6a7b8_add_hot_path_indexes.py"
    )
    spec = importlib.util.spec_from_file_location("mig_indexes", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    names = {name for name, _, _ in mod.INDEXES}
    assert names == {
        "ix_subtasks_task_id",
        "ix_tasks_intent_id",
        "ix_messages_session_id",
    }
    assert mod.down_revision == "b2c3d4e5f6a7"
