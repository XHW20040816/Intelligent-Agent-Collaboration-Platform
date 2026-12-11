"""恢复演练脚本的行为测试。

演练脚本一旦误判"恢复成功"，运维就会带着坏库上线；误判"目标库是隔离库"
则会直接覆盖真实数据。因此断言集中在三件事：隔离库闸门、恢复命令怎么发、
校验失败是否必定非 0 退出。
"""
from __future__ import annotations

import argparse
import gzip
import json
import subprocess
import sys
import types

import pytest


def _load():
    import importlib

    return importlib.import_module("scripts.restore_drill")


def _completed(returncode: int = 0, stderr: str = "", stdout: str = ""):
    return subprocess.CompletedProcess(args=["psql"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _args(**kwargs) -> argparse.Namespace:
    payload = {
        "dump": "",
        "latest": False,
        "target_url": "postgresql://postgres:postgres@localhost:5432/iacp_drill",
        "source_url": "postgresql://postgres:postgres@localhost:5432/iacp",
        "force": False,
        "recreate": False,
        "json_out": "",
    }
    payload.update(kwargs)
    return argparse.Namespace(**payload)


def test_parts_parses_sqlalchemy_url():
    drill = _load()
    parts = drill._parts("postgresql+asyncpg://iacp:p%40ss@db.local:6543/iacp_db")
    assert parts == {
        "host": "db.local",
        "port": "6543",
        "user": "iacp",
        "password": "p@ss",
        "dbname": "iacp_db",
    }


def test_redact_keeps_url_when_password_empty():
    drill = _load()
    assert drill._redact("postgresql://postgres@localhost:5432/iacp") == (
        "postgresql://postgres@localhost:5432/iacp"
    )
    masked = drill._redact("postgresql://postgres:secret@localhost:5432/iacp")
    assert "secret" not in masked and "***" in masked


def test_async_url_conversion():
    drill = _load()
    assert drill._async_url("postgresql://u@h/db") == "postgresql+asyncpg://u@h/db"
    assert drill._async_url("postgresql+asyncpg://u@h/db") == "postgresql+asyncpg://u@h/db"
    assert drill._async_url("sqlite:///x.db") == "sqlite:///x.db"


def test_pick_dump_requires_explicit_or_latest(tmp_path):
    drill = _load()
    with pytest.raises(ValueError):
        drill.pick_dump("", False)
    with pytest.raises(FileNotFoundError):
        drill.pick_dump(str(tmp_path / "nope.sql.gz"), False)


def test_pick_latest_returns_newest(tmp_path, monkeypatch):
    drill = _load()
    monkeypatch.setattr(drill, "_backup_dir", lambda: tmp_path)
    old = tmp_path / "iacp-20260101-000000.sql.gz"
    old.write_bytes(b"old")
    newest = tmp_path / "iacp-20260611-120000.sql.gz"
    newest.write_bytes(b"new")
    assert drill.pick_dump("", True) == newest
    newest.unlink()
    assert drill.pick_dump("", True) == old
    old.unlink()
    with pytest.raises(FileNotFoundError):
        drill.pick_dump("", True)


def test_assert_scratch_target_blocks_source_db_and_unknown_names():
    drill = _load()
    source = drill._parts("postgresql://u:p@localhost:5432/iacp")
    with pytest.raises(ValueError):
        drill.assert_scratch_target(dict(source), source)
    with pytest.raises(ValueError):
        drill.assert_scratch_target(
            {"host": "other", "port": "5432", "user": "u", "password": "",
             "dbname": "production"},
            source,
        )
    # --force 允许非常规命名
    drill.assert_scratch_target(
        {"host": "other", "port": "5432", "user": "u", "password": "",
         "dbname": "production"},
        source,
        force=True,
    )


def test_ensure_database_created_existing_and_recreated(monkeypatch):
    drill = _load()
    state = {"exists": "", "code": 0}
    calls = []

    def _run(cmd, **kwargs):
        calls.append(cmd)
        if any("pg_database" in part for part in cmd):
            return _completed(state["code"], stdout=state["exists"])
        return _completed(0)

    monkeypatch.setattr(drill.subprocess, "run", _run)
    target = {"host": "h", "port": "5432", "user": "u", "password": "p", "dbname": "iacp_drill"}

    assert drill.ensure_database("psql", target) == {"created": True, "recreated": False}
    assert any('CREATE DATABASE "iacp_drill"' in part for part in calls[1])

    calls.clear()
    state["exists"] = "1\n"
    assert drill.ensure_database("psql", target) == {"created": False, "recreated": False}
    assert len(calls) == 1  # 已存在且不重建时不应再发 DDL

    calls.clear()
    assert drill.ensure_database("psql", target, recreate=True) == {
        "created": True,
        "recreated": True,
    }
    assert any("DROP DATABASE IF EXISTS" in part for part in calls[1])
    assert any("CREATE DATABASE" in part for part in calls[2])


def test_ensure_database_failure_is_raised(monkeypatch):
    drill = _load()
    target = {"host": "h", "port": "5432", "user": "u", "password": "", "dbname": "iacp_drill"}

    monkeypatch.setattr(
        drill.subprocess, "run", lambda *a, **k: _completed(1, stderr="conn refused")
    )
    with pytest.raises(RuntimeError):
        drill.ensure_database("psql", target)

    def _create_fails(cmd, **kwargs):
        if any("pg_database" in part for part in cmd):
            return _completed(0, stdout="")
        return _completed(1, stderr="permission denied")

    monkeypatch.setattr(drill.subprocess, "run", _create_fails)
    with pytest.raises(RuntimeError):
        drill.ensure_database("psql", target)

    def _drop_fails(cmd, **kwargs):
        if any("pg_database" in part for part in cmd):
            return _completed(0, stdout="1\n")
        return _completed(1, stderr="drop denied")

    monkeypatch.setattr(drill.subprocess, "run", _drop_fails)
    with pytest.raises(RuntimeError):
        drill.ensure_database("psql", target, recreate=True)


def test_restore_streams_decompressed_sql_and_reports_failure(tmp_path, monkeypatch):
    drill = _load()
    dump = tmp_path / "iacp-20260101-000000.sql.gz"
    with gzip.open(dump, "wb") as handle:
        handle.write(b"SELECT 1;\n")

    class _Stdin:
        def __init__(self):
            self.data = b""
            self.closed = False

        def write(self, chunk):
            self.data += chunk
            return len(chunk)

        def close(self):
            self.closed = True

    class _Proc:
        def __init__(self, code):
            self.stdin = _Stdin()
            self._code = code

        def wait(self):
            return self._code

    seen = {}

    def _popen(cmd, **kwargs):
        proc = _Proc(0)
        seen["cmd"] = cmd
        seen["proc"] = proc
        return proc

    monkeypatch.setattr(drill.subprocess, "Popen", _popen)
    drill.restore("psql", dump, {"host": "h", "port": "5432", "user": "u",
                                 "password": "p", "dbname": "iacp_drill"})
    assert seen["cmd"][:3] == ["psql", "--set", "ON_ERROR_STOP=1"]
    # 送进 psql 的必须是解压后的 SQL，而不是 gzip 字节（0x8b 事故的回归点）
    assert seen["proc"].stdin.data == b"SELECT 1;\n"
    assert seen["proc"].stdin.closed is True

    monkeypatch.setattr(drill.subprocess, "Popen", lambda *a, **k: _Proc(1))
    with pytest.raises(RuntimeError):
        drill.restore("psql", dump, {"host": "h", "port": "5432", "user": "u",
                                     "password": "", "dbname": "iacp_drill"})


@pytest.mark.asyncio
async def test_verify_compares_versions_counts_and_chain(monkeypatch):
    drill = _load()

    async def _collect(url, tables):
        if "drill" in url:
            return "e3f4a5b6c7d8", {t: 3 for t in tables}
        return "e3f4a5b6c7d8", {t: 3 for t in tables}

    async def _chain(url):
        return {"valid": True, "checked": 3, "broken_at": "", "reason": ""}

    monkeypatch.setattr(drill, "_collect", _collect)
    monkeypatch.setattr(drill, "_audit_chain", _chain)
    result = await drill.verify(
        "postgresql+asyncpg://u@h:5432/iacp_drill", "postgresql+asyncpg://u@h:5432/iacp",
        ("users", "tasks"),
    )
    assert result["ok"] is True
    assert result["rows"]["users"] == {"source": 3, "target": 3, "ok": True}

    async def _collect_mismatch(url, tables):
        return ("old" if "drill" in url else "new"), {t: (1 if "drill" in url else 2) for t in tables}

    async def _chain_broken(url):
        return {"valid": False, "checked": 1, "broken_at": "x", "reason": "hash mismatch"}

    monkeypatch.setattr(drill, "_collect", _collect_mismatch)
    monkeypatch.setattr(drill, "_audit_chain", _chain_broken)
    broken = await drill.verify(
        "postgresql+asyncpg://u@h:5432/iacp_drill", "postgresql+asyncpg://u@h:5432/iacp",
        ("users",),
    )
    assert broken["ok"] is False
    assert broken["alembic_version"]["ok"] is False
    assert broken["rows"]["users"]["ok"] is False


def test_run_drill_ok_path(tmp_path, monkeypatch):
    drill = _load()
    dump = tmp_path / "iacp-20260101-000000.sql.gz"
    dump.write_bytes(b"x" * 1024)

    monkeypatch.setattr(drill, "_psql", lambda: "psql")
    monkeypatch.setattr(drill, "ensure_database", lambda psql, target, recreate=False: True)
    monkeypatch.setattr(drill, "restore", lambda psql, path, target: None)

    async def _fake_verify(target_url, source_url, tables):
        return {"alembic_version": {"source": "h", "target": "h", "ok": True},
                "rows": {}, "audit_chain": {"valid": True, "checked": 0}, "ok": True}

    monkeypatch.setattr(drill, "verify", _fake_verify)
    report = drill.run_drill(_args(dump=str(dump)))
    assert report["ok"] is True
    assert [step["name"] for step in report["steps"]] == [
        "target_is_isolated", "ensure_database", "restore", "verify",
    ]
    assert report["dump"]["size_mb"] >= 0


def test_run_drill_fails_fast_on_non_isolated_target(tmp_path, monkeypatch):
    drill = _load()
    dump = tmp_path / "iacp-20260101-000000.sql.gz"
    dump.write_bytes(b"x")
    monkeypatch.setattr(drill, "_psql", lambda: "psql")
    report = drill.run_drill(
        _args(
            dump=str(dump),
            source_url="postgresql://u@localhost:5432/iacp",
            target_url="postgresql://u@localhost:5432/iacp",
        )
    )
    assert report["ok"] is False
    assert report["steps"][0]["status"] == "FAIL"
    assert "拒绝演练" in report["steps"][0]["detail"]


def test_run_drill_reports_verify_failure(tmp_path, monkeypatch):
    drill = _load()
    dump = tmp_path / "iacp-20260101-000000.sql.gz"
    dump.write_bytes(b"x")
    monkeypatch.setattr(drill, "_psql", lambda: "psql")
    monkeypatch.setattr(drill, "ensure_database", lambda psql, target, recreate=False: False)
    monkeypatch.setattr(drill, "restore", lambda psql, path, target: None)

    async def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(drill, "verify", _boom)
    report = drill.run_drill(_args(dump=str(dump)))
    assert report["ok"] is False
    assert report["steps"][-1]["name"] == "verify"
    assert report["steps"][-1]["status"] == "FAIL"


def test_run_drill_stops_when_restore_or_ensure_fails(tmp_path, monkeypatch):
    drill = _load()
    dump = tmp_path / "iacp-20260101-000000.sql.gz"
    dump.write_bytes(b"x")
    monkeypatch.setattr(drill, "_psql", lambda: "psql")

    def _ensure_boom(psql, target, recreate=False):
        raise RuntimeError("create failed")

    monkeypatch.setattr(drill, "ensure_database", _ensure_boom)
    report = drill.run_drill(_args(dump=str(dump)))
    assert report["steps"][-1]["name"] == "ensure_database"
    assert report["steps"][-1]["status"] == "FAIL"

    monkeypatch.setattr(drill, "ensure_database", lambda psql, target, recreate=False: True)

    def _restore_boom(psql, path, target):
        raise RuntimeError("psql failed")

    monkeypatch.setattr(drill, "restore", _restore_boom)
    report = drill.run_drill(_args(dump=str(dump)))
    assert report["steps"][-1]["name"] == "restore"
    assert report["steps"][-1]["status"] == "FAIL"


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeConn:
    def __init__(self):
        self.queries: list[str] = []

    async def execute(self, statement):
        sql = str(statement)
        self.queries.append(sql)
        return _FakeResult("e3f4a5b6c7d8" if "alembic_version" in sql else 5)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeEngine:
    def __init__(self):
        self.connection = _FakeConn()

    def connect(self):
        return self.connection

    async def dispose(self):
        return None


@pytest.mark.asyncio
async def test_collect_reads_version_and_counts(monkeypatch):
    drill = _load()
    import sqlalchemy.ext.asyncio as sa_async

    engine = _FakeEngine()
    monkeypatch.setattr(sa_async, "create_async_engine", lambda *a, **k: engine)
    version, counts = await drill._collect("postgresql+asyncpg://u@h/x", ("users", "tasks"))
    assert version == "e3f4a5b6c7d8"
    assert counts == {"users": 5, "tasks": 5}
    assert any('count(*) from "users"' in q for q in engine.connection.queries)


@pytest.mark.asyncio
async def test_audit_chain_runs_verify_against_target(monkeypatch):
    drill = _load()
    import sqlalchemy.ext.asyncio as sa_async

    captured = {}

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(sa_async, "create_async_engine", lambda *a, **k: _FakeEngine())
    monkeypatch.setattr(sa_async, "async_sessionmaker", lambda *a, **k: (lambda: _Session()))

    fake_module = types.ModuleType("app.services.audit_chain")

    async def _verify(db, limit=1000):
        captured["called"] = True
        return {"valid": True, "checked": 3}

    fake_module.verify = _verify
    monkeypatch.setitem(sys.modules, "app.services.audit_chain", fake_module)

    result = await drill._audit_chain("postgresql+asyncpg://u@h/iacp_drill")
    assert result["valid"] is True
    assert captured["called"] is True


def test_main_exit_codes_and_json(tmp_path, monkeypatch, capsys):
    drill = _load()
    out = tmp_path / "drill.json"

    monkeypatch.setattr(drill, "run_drill", lambda args: {
        "started_at": "t", "steps": [{"name": "verify", "status": "PASS",
                                       "detail": {}, "elapsed_s": 0.1}],
        "verification": {"alembic_version": {"source": "h", "target": "h"},
                          "rows": {"users": {"source": 1, "target": 1, "ok": True}},
                          "audit_chain": {"valid": True, "checked": 1}},
        "ok": True,
    })
    assert drill.main(["--dump", "x", "--target-url", "postgresql://u@h/iacp_drill",
                       "--json-out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "users: source=1 target=1 OK" in printed
    assert json.loads(out.read_text(encoding="utf-8"))["ok"] is True

    monkeypatch.setattr(drill, "run_drill", lambda args: {"steps": [], "ok": False})
    assert drill.main(["--dump", "x", "--target-url", "postgresql://u@h/iacp_drill"]) == 1


def test_main_blocked_when_dump_missing(capsys):
    drill = _load()
    code = drill.main(["--dump", "no-such-dump.sql.gz", "--target-url",
                       "postgresql://u@h:5432/iacp_drill"])
    assert code == 2
    assert "BLOCKED" in capsys.readouterr().out
