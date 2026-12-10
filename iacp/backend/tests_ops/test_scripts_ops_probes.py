"""运维脚本（探针 / 一次性修复 / 账号准备）的行为测试。

这些脚本的共同点是"错了就会静默改坏数据"，所以用例断言的是它们**做了什么**
（执行了哪些 SQL、返回哪个退出码、打印了什么），而不是只让行号跑过。
数据库与容器都打桩：本目录不需要 postgres / redis。
"""
from __future__ import annotations

import asyncio
import io
import os
import runpy
import types
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"


def _import_script(name: str):
    """按真实模块导入脚本（``scripts`` 是命名空间包）。

    ``runpy.run_path`` 返回的是 globals 的**副本**，patch 返回值不会影响
    函数里的全局查找；需要替换模块级常量时用 importlib 拿到真模块对象。
    """
    import importlib

    return importlib.import_module(f"scripts.{name}")


# ─── worker_healthcheck（就绪探针） ──────────────────────────────────


def _load_healthcheck():
    import importlib

    return importlib.import_module("scripts.worker_healthcheck")


def test_read_consumers_parses_heartbeat_line():
    health = _load_healthcheck()

    assert health.read_consumers("pid=1\nconsumers=2/3\n") == (2, 3)
    assert health.read_consumers("consumers=0/0") == (0, 0)


def test_read_consumers_absent_or_broken():
    health = _load_healthcheck()

    assert health.read_consumers("pid=1\n") is None
    assert health.read_consumers("consumers=alive/total") is None
    assert health.read_consumers("consumers=not-an-int/3") is None


def test_healthcheck_missing_file_is_not_ready(monkeypatch, tmp_path, capsys):
    health = _load_healthcheck()
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(tmp_path / "absent.health"))

    assert health.main() == 1
    assert "心跳文件不存在" in capsys.readouterr().out


def test_healthcheck_ok_without_consumer_line(monkeypatch, tmp_path, capsys):
    health = _load_healthcheck()
    path = tmp_path / "ok.health"
    path.write_text("pid=1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    assert health.main() == 0
    assert "心跳正常" in capsys.readouterr().out


def test_healthcheck_fails_when_heartbeat_is_stale(monkeypatch, tmp_path, capsys):
    health = _load_healthcheck()
    path = tmp_path / "stale.health"
    path.write_text("pid=1\n", encoding="utf-8")
    old = datetime.now(timezone.utc).timestamp() - 600
    os.utime(path, (old, old))
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    assert health.main() == 1
    assert "心跳过期" in capsys.readouterr().out


def test_healthcheck_fails_when_no_consumer_connected(monkeypatch, tmp_path, capsys):
    health = _load_healthcheck()
    path = tmp_path / "noconsumer.health"
    path.write_text("pid=1\nconsumers=0/2\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    # 进程活着、心跳正常，但一个消费者都没入组：任务永远不会被消费
    assert health.main() == 1
    assert "订阅全部未连接: 0/2" in capsys.readouterr().out


def test_healthcheck_reports_connected_consumers(monkeypatch, tmp_path, capsys):
    health = _load_healthcheck()
    path = tmp_path / "connected.health"
    path.write_text("consumers=2/2\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    assert health.main() == 0
    assert "订阅 2/2 已连接" in capsys.readouterr().out


def test_healthcheck_tolerates_bad_stale_env(monkeypatch, tmp_path):
    health = _load_healthcheck()
    path = tmp_path / "env.health"
    path.write_text("pid=1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))
    monkeypatch.setenv("WORKER_HEARTBEAT_STALE_SECONDS", "sixty")

    # 阈值写法非法时回退 60s，不能因此把健康的副本判死
    assert health.main() == 0


def test_healthcheck_unreadable_file_treated_as_no_consumers(monkeypatch, tmp_path):
    health = _load_healthcheck()
    path = tmp_path / "locked.health"
    path.write_text("consumers=1/1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    real_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(path):
            raise OSError("permission denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", guarded_open)

    # 读不到内容时只按"心跳新鲜"判定，不影响就绪
    assert health.main() == 0


def test_healthcheck_cli_exit_code(monkeypatch, tmp_path):
    path = tmp_path / "cli.health"
    path.write_text("consumers=0/1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEALTH_FILE", str(path))

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS_DIR / "worker_healthcheck.py"), run_name="__main__")

    assert exc.value.code == 1


# ─── create_ci_scratch_db ────────────────────────────────────────────


class _FakePgConn:
    def __init__(self, exists):
        self._exists = exists
        self.executed: list[str] = []
        self.closed = False

    async def fetchval(self, sql):
        return 1 if self._exists else None

    async def execute(self, sql):
        self.executed.append(sql)

    async def close(self):
        self.closed = True


def _patch_asyncpg(monkeypatch, conn):
    module = types.SimpleNamespace(connect=_async_return(conn))
    monkeypatch.setitem(__import__("sys").modules, "asyncpg", module)
    return conn


def _async_return(value):
    async def _call(*args, **kwargs):
        return value

    return _call


def test_create_ci_db_creates_when_absent(monkeypatch, capsys):
    conn = _FakePgConn(exists=False)
    _patch_asyncpg(monkeypatch, conn)
    module = runpy.run_path(
        str(SCRIPTS_DIR / "create_ci_scratch_db.py"), run_name="not_main"
    )

    asyncio.run(module["main"]())

    assert conn.executed == ["CREATE DATABASE iacp_ci"]
    assert conn.closed is True
    assert "created iacp_ci" in capsys.readouterr().out


def test_create_ci_db_is_idempotent(monkeypatch, capsys):
    conn = _FakePgConn(exists=True)
    _patch_asyncpg(monkeypatch, conn)
    module = runpy.run_path(
        str(SCRIPTS_DIR / "create_ci_scratch_db.py"), run_name="not_main"
    )

    asyncio.run(module["main"]())

    assert conn.executed == []
    assert "iacp_ci exists" in capsys.readouterr().out


def test_create_ci_db_cli_runs_main(monkeypatch, capsys):
    _patch_asyncpg(monkeypatch, _FakePgConn(exists=True))

    runpy.run_path(str(SCRIPTS_DIR / "create_ci_scratch_db.py"), run_name="__main__")

    assert "iacp_ci exists" in capsys.readouterr().out


# ─── cleanup_r36_users ───────────────────────────────────────────────


class _FakeConn:
    def __init__(self, rowcount=2):
        self.rowcount = rowcount
        self.statements: list[str] = []

    async def execute(self, statement):
        self.statements.append(str(statement))
        return self


class _FakeEngine:
    def __init__(self, conn=None):
        self.conn = conn or _FakeConn()
        self.disposed = False

    def begin(self):
        engine = self

        class _Ctx:
            async def __aenter__(self):
                return engine.conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def dispose(self):
        self.disposed = True


def test_cleanup_r36_users_deletes_only_test_prefix(monkeypatch, capsys):
    engine = _FakeEngine(_FakeConn(rowcount=7))
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", lambda url: engine
    )
    module = runpy.run_path(
        str(SCRIPTS_DIR / "cleanup_r36_users.py"), run_name="not_main"
    )

    asyncio.run(module["main"]())

    # 必须带 LIKE 前缀条件：没有 WHERE 的 DELETE 等于清空用户表
    assert engine.conn.statements == ["DELETE FROM users WHERE username LIKE 'r36-%'"]
    assert engine.disposed is True
    assert "deleted: 7" in capsys.readouterr().out


def test_cleanup_r36_users_cli_guard(monkeypatch, capsys):
    engine = _FakeEngine()
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", lambda url: engine
    )

    runpy.run_path(str(SCRIPTS_DIR / "cleanup_r36_users.py"), run_name="__main__")

    assert "deleted: 2" in capsys.readouterr().out


# ─── reset_audit_chain ───────────────────────────────────────────────


class _Session:
    def __init__(self, results=None):
        self.statements: list[str] = []
        self.added: list = []
        self.committed = False
        self._results = list(results or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        self.statements.append(str(statement))
        if self._results:
            return self._results.pop(0)
        return None

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    def __call__(self):
        # async_sessionmaker(...) 返回的是"会话工厂"，这里让它指向同一个假会话
        return self


def _session_factory(session):
    def factory(*args, **kwargs):
        return session

    return factory


def test_reset_audit_chain_clears_hashes_and_anchor(monkeypatch, capsys):
    session = _Session()
    engine = _FakeEngine()
    module = _import_script("reset_audit_chain")
    monkeypatch.setattr(module, "create_async_engine", lambda *a, **k: engine)
    monkeypatch.setattr(module, "async_sessionmaker", _session_factory(session))

    asyncio.run(module.main())

    joined = "\n".join(session.statements)
    assert "UPDATE audit_logs SET prev_hash = '', hash = ''" in joined
    assert "DELETE FROM system_config WHERE key = 'audit_chain_anchor'" in joined
    assert session.committed is True
    assert engine.disposed is True
    assert "audit chain reset done" in capsys.readouterr().out


class _Scalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items

    def first(self):
        return self._items[0] if self._items else None


class _Result:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _Scalars(self._items)


def _audit_row(row_id: str, created_at: datetime):
    return types.SimpleNamespace(
        id=row_id,
        actor_id="u-1",
        actor_name="管理员",
        actor_role="admin",
        action="login",
        target_type="user",
        target_id="u-1",
        detail="{}",
        status_code=200,
        ip="127.0.0.1",
        request_id="r-1",
        created_at=created_at,
        prev_hash="旧值",
        hash="旧哈希",
    )


def test_fix_audit_chain_rebuilds_hash_chain(monkeypatch, capsys):
    rows = [
        _audit_row("a", datetime(2026, 1, 1, 0, 0, 0)),
        _audit_row("b", datetime(2026, 1, 1, 0, 0, 1)),
    ]
    anchor = types.SimpleNamespace(key="audit_chain_anchor", value="stale-anchor")
    session = _Session([_Result(rows), _Result([anchor])])
    engine = _FakeEngine()
    module = _import_script("fix_audit_chain_canonical")
    monkeypatch.setattr(module, "create_async_engine", lambda *a, **k: engine)
    monkeypatch.setattr(module, "async_sessionmaker", _session_factory(session))

    asyncio.run(module.main())

    from app.services.audit_chain import compute_hash

    # 链必须从链头重新首尾相接，且内容不变（只重算 hash）
    assert rows[0].prev_hash == ""
    assert rows[1].prev_hash == rows[0].hash
    assert rows[0].hash == compute_hash("", rows[0])
    assert rows[1].hash == compute_hash(rows[0].hash, rows[1])
    assert anchor.value == "", "锚点必须归零，否则 verify 仍从旧锚点回放"
    assert session.added == []
    assert "re-chained 2 sealed rows" in capsys.readouterr().out


def test_fix_audit_chain_creates_missing_anchor(monkeypatch):
    rows = [_audit_row("a", datetime(2026, 1, 1))]
    session = _Session([_Result(rows), _Result([])])
    module = _import_script("fix_audit_chain_canonical")
    monkeypatch.setattr(module, "create_async_engine", lambda *a, **k: _FakeEngine())
    monkeypatch.setattr(module, "async_sessionmaker", _session_factory(session))

    asyncio.run(module.main())

    assert len(session.added) == 1
    assert session.added[0].key == "audit_chain_anchor"
    assert session.added[0].value == ""
    assert session.committed is True


def test_reset_audit_chain_cli_guard(monkeypatch, capsys):
    session = _Session()
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", lambda *a, **k: _FakeEngine()
    )
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.async_sessionmaker", _session_factory(session)
    )

    runpy.run_path(str(SCRIPTS_DIR / "reset_audit_chain.py"), run_name="__main__")

    assert "audit chain reset done" in capsys.readouterr().out


def test_fix_audit_chain_cli_guard(monkeypatch, capsys):
    rows = [_audit_row("a", datetime(2026, 1, 1))]
    session = _Session([_Result(rows), _Result([])])
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", lambda *a, **k: _FakeEngine()
    )
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.async_sessionmaker", _session_factory(session)
    )

    runpy.run_path(
        str(SCRIPTS_DIR / "fix_audit_chain_canonical.py"), run_name="__main__"
    )

    assert "re-chained 1 sealed rows" in capsys.readouterr().out


# ─── gen_mutation_target ─────────────────────────────────────────────


def test_gen_mutation_target_extracts_real_function():
    module = _import_script("gen_mutation_target")

    body = module.extract()

    assert body.startswith("def build_changes(")
    # 抽取必须包含函数体而不是只有签名
    assert "redacted" in body


def test_gen_mutation_target_writes_copy(monkeypatch, tmp_path, capsys):
    module = _import_script("gen_mutation_target")
    root = tmp_path / "backend"
    (root / "scripts").mkdir(parents=True)
    target = root / "scripts" / "mutation_target_audit.py"
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "TARGET", target)

    assert module.main() == 0

    text = target.read_text(encoding="utf-8")
    assert "自动生成（scripts/gen_mutation_target.py）：勿手改" in text
    assert "def build_changes(" in text
    assert "已生成" in capsys.readouterr().out
    assert text == module.HEADER + module.extract() + "\n"


def test_gen_mutation_target_fails_when_function_missing(monkeypatch, tmp_path):
    module = _import_script("gen_mutation_target")
    source = tmp_path / "audit.py"
    source.write_text("def other():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(module, "SOURCE", source)

    with pytest.raises(SystemExit, match="未找到 build_changes"):
        module.extract()


def test_mutation_target_copy_behaves_like_real_implementation():
    """变异对象必须与真实 build_changes 完全同行为，否则变异测试结论无效。"""
    from app.core import audit

    target = _import_script("mutation_target_audit")
    before = {"name": "a", "password": "old", "same": 1}
    after = {"name": "b", "password": "new", "same": 1}

    assert target.build_changes(before, after, redact={"password"}) == {
        "name": {"before": "a", "after": "b"},
        "password": {"before": "***", "after": "***", "redacted": True},
    }
    # 显式字段列表只比较给定字段；空输入返回空 diff
    assert target.build_changes(before, after, fields=["name"]) == {
        "name": {"before": "a", "after": "b"}
    }
    assert target.build_changes(None, None) == {}
    for kwargs in ({}, {"fields": ["name"]}, {"redact": {"password"}}):
        assert target.build_changes(before, after, **kwargs) == audit.build_changes(
            before, after, **kwargs
        )


# ─── seed_e2e_users ─────────────────────────────────────────────────


class _FakeUrlResponse:
    def __init__(self, status=201):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _load_seed_users(monkeypatch, api_base="http://127.0.0.1:8010"):
    module = _import_script("seed_e2e_users")
    monkeypatch.setattr(module, "API_BASE", api_base)
    return module


def test_seed_users_registers_accounts(monkeypatch, capsys):
    module = _load_seed_users(monkeypatch)
    sent: list[str] = []

    def fake_urlopen(request, timeout=0):
        sent.append(request.full_url)
        return _FakeUrlResponse(201)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    module.main()

    assert sent == [
        "http://127.0.0.1:8010/api/v1/auth/register",
        "http://127.0.0.1:8010/api/v1/auth/register",
    ]
    out = capsys.readouterr().out
    assert "admin: registered (201)" in out
    assert "demo_user: registered (201)" in out


def test_seed_users_skips_existing_account(monkeypatch, capsys):
    module = _load_seed_users(monkeypatch)

    def fake_urlopen(request, timeout=0):
        raise urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", None, io.BytesIO("用户已存在".encode())
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    module.main()

    out = capsys.readouterr().out
    assert out.count("already exists, skip") == 2


def test_seed_users_fails_on_unexpected_http_error(monkeypatch):
    module = _load_seed_users(monkeypatch)

    def fake_urlopen(request, timeout=0):
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", None, io.BytesIO(b"no bootstrap token")
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    with pytest.raises(SystemExit, match="register failed 403"):
        module.main()


def test_seed_users_sends_bootstrap_header_for_admin(monkeypatch):
    module = _load_seed_users(monkeypatch)
    monkeypatch.setattr(module, "BOOTSTRAP", "boot-token")
    headers: list[dict] = []

    def fake_urlopen(request, timeout=0):
        headers.append(dict(request.header_items()))
        return _FakeUrlResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    module.main()

    assert headers[0]["X-bootstrap-token"] == "boot-token"
    # 普通用户注册不需要 bootstrap 令牌
    assert "X-bootstrap-token" not in headers[1]


def test_seed_users_guard_blocks_weak_passwords_on_remote_target(monkeypatch):
    module = _load_seed_users(monkeypatch, api_base="https://prod.example.com")

    with pytest.raises(SystemExit, match="拒绝在非本机目标"):
        module._guard_target()


def test_seed_users_guard_allows_remote_with_explicit_passwords(monkeypatch):
    module = _load_seed_users(monkeypatch, api_base="https://prod.example.com")
    strong = [
        ("admin", "S3cure-Admin", "系统管理员", True),
        ("demo_user", "S3cure-Demo", "演示用户", False),
    ]
    monkeypatch.setattr(module, "ACCOUNTS", strong)

    module._guard_target()


def test_seed_users_cli_guard(monkeypatch, capsys):
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout=0: _FakeUrlResponse()
    )

    runpy.run_path(str(SCRIPTS_DIR / "seed_e2e_users.py"), run_name="__main__")

    assert "admin: registered" in capsys.readouterr().out
