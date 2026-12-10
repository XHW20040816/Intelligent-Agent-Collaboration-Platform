"""备份 / 归档类脚本：PostgreSQL 逻辑备份、ChromaDB 向量备份、产物归档到 OSS。

打桩边界：``subprocess``（pg_dump / psql）、ChromaDB 客户端、对象存储。
用例断言的是"命令怎么拼、哪些文件被删、校验失败会不会拒绝恢复"这些真正会
造成数据事故的点。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import runpy
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"


def _import_script(name: str):
    import importlib

    return importlib.import_module(f"scripts.{name}")


# ─── pg_backup ───────────────────────────────────────────────────────


def test_db_parts_decodes_asyncpg_url(monkeypatch):
    pg = _import_script("pg_backup")
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+asyncpg://iacp:p%40ss@db.internal:5433/iacp_prod"
    )

    parts = pg._db_parts()

    # libpq 不认识 postgresql+asyncpg://，且密码里的 @ 必须解码
    assert parts == {
        "host": "db.internal",
        "port": "5433",
        "user": "iacp",
        "password": "p@ss",
        "dbname": "iacp_prod",
    }


def test_db_parts_defaults(monkeypatch):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres@localhost")

    parts = pg._db_parts()

    assert parts["port"] == "5432"
    assert parts["dbname"] == "iacp"
    assert parts["password"] == ""


def test_tool_prefers_explicit_env(monkeypatch):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("PG_DUMP", "/opt/pg/bin/pg_dump")

    assert pg._tool("pg_dump", "PG_DUMP") == "/opt/pg/bin/pg_dump"


def test_tool_uses_which_then_fallback(monkeypatch, tmp_path):
    pg = _import_script("pg_backup")
    monkeypatch.delenv("PG_PSQL", raising=False)
    monkeypatch.setattr(pg.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert pg._tool("psql", "PG_PSQL") == "/usr/bin/psql"

    monkeypatch.setattr(pg.shutil, "which", lambda name: None)
    fallback = tmp_path / "psql"
    fallback.write_text("", encoding="utf-8")

    assert pg._tool("psql", "PG_PSQL", str(fallback)) == str(fallback)


def test_tool_explains_when_missing(monkeypatch):
    pg = _import_script("pg_backup")
    monkeypatch.delenv("PG_DUMP", raising=False)
    monkeypatch.setattr(pg.shutil, "which", lambda name: None)

    with pytest.raises(SystemExit, match="找不到 pg_dump"):
        pg._tool("pg_dump", "PG_DUMP")


def test_apply_pg_env_maps_libpq_variables(monkeypatch):
    pg = _import_script("pg_backup")
    monkeypatch.delenv("PGPASSWORD", raising=False)

    env = pg._apply_pg_env(
        {"host": "h", "port": "5432", "user": "u", "password": "", "dbname": "d"}
    )
    assert env["PGHOST"] == "h"
    assert env["PGDATABASE"] == "d"
    # 空密码不能写成 PGPASSWORD=""，否则 libpq 会当作"提供了空密码"
    assert "PGPASSWORD" not in env

    env = pg._apply_pg_env(
        {"host": "h", "port": "1", "user": "u", "password": "secret", "dbname": "d"}
    )
    assert env["PGPASSWORD"] == "secret"


def test_backup_dir_is_created(monkeypatch, tmp_path):
    pg = _import_script("pg_backup")
    target = tmp_path / "nested" / "pg"
    monkeypatch.setenv("PG_BACKUP_DIR", str(target))

    assert pg._backup_dir() == target
    assert target.is_dir()


def _fake_pg_dump(record: list[list[str]]):
    def run(cmd, **kwargs):
        record.append(list(cmd))
        # pg_dump --file <path>：模拟真实产物，供后续 gzip
        path = Path(cmd[cmd.index("--file") + 1])
        path.write_text("-- dump\nSELECT 1;\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    return run


def test_cmd_backup_writes_gzip_and_prunes_old(monkeypatch, tmp_path, capsys):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("PG_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@localhost:5432/iacp")
    commands: list[list[str]] = []
    monkeypatch.setattr(pg.subprocess, "run", _fake_pg_dump(commands))
    monkeypatch.setattr(pg, "_tool", lambda *a, **k: "pg_dump")

    old = tmp_path / "iacp-20200101-000000.sql.gz"
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 30 * 86400,) * 2)

    assert pg.cmd_backup(types.SimpleNamespace()) == 0

    (new_backup,) = [p for p in tmp_path.glob("iacp-*.sql.gz") if p != old]
    with gzip.open(new_backup, "rb") as handle:
        assert handle.read().replace(b"\r\n", b"\n") == b"-- dump\nSELECT 1;\n"
    # 中间未压缩文件必须清理，否则每跑一次磁盘就多一份明文
    assert not list(tmp_path.glob("iacp-*.sql"))
    assert not old.exists(), "超过保留期的备份应被清理"
    assert "--no-owner" in commands[0]
    out = capsys.readouterr().out
    assert "[backup] 完成" in out
    assert "清理过期备份" in out


def test_cmd_backup_keeps_files_when_retention_disabled(monkeypatch, tmp_path, capsys):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("PG_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("PG_BACKUP_KEEP_DAYS", "0")
    monkeypatch.setattr(pg.subprocess, "run", _fake_pg_dump([]))
    monkeypatch.setattr(pg, "_tool", lambda *a, **k: "pg_dump")
    old = tmp_path / "iacp-20200101-000000.sql.gz"
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 30 * 86400,) * 2)

    pg.cmd_backup(types.SimpleNamespace())

    assert old.exists(), "保留天数 <=0 表示不清理，不能仍按默认 7 天删文件"
    assert "清理过期备份" not in capsys.readouterr().out


def test_cmd_list_prints_backups(monkeypatch, tmp_path, capsys):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("PG_BACKUP_DIR", str(tmp_path))
    (tmp_path / "iacp-b.sql.gz").write_bytes(b"1234")
    (tmp_path / "iacp-a.sql.gz").write_bytes(b"12")
    (tmp_path / "ignore.sql.gz").write_bytes(b"x")

    assert pg.cmd_list(types.SimpleNamespace()) == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert lines == ["iacp-a.sql.gz\t2 bytes", "iacp-b.sql.gz\t4 bytes"]


def test_cmd_restore_requires_confirmation(tmp_path, capsys):
    pg = _import_script("pg_backup")
    source = tmp_path / "iacp.sql"
    source.write_text("", encoding="utf-8")

    code = pg.cmd_restore(types.SimpleNamespace(yes=False, file=str(source), clean=False))

    assert code == 2
    assert "--yes" in capsys.readouterr().err


def test_cmd_restore_rejects_missing_file(tmp_path, capsys):
    pg = _import_script("pg_backup")

    code = pg.cmd_restore(
        types.SimpleNamespace(yes=True, file=str(tmp_path / "absent.sql.gz"), clean=False)
    )

    assert code == 2
    assert "备份文件不存在" in capsys.readouterr().err


def test_cmd_restore_gunzips_and_passes_clean(monkeypatch, tmp_path, capsys):
    pg = _import_script("pg_backup")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/iacp")
    monkeypatch.setattr(pg, "_tool", lambda *a, **k: "psql")
    source = tmp_path / "iacp-1.sql.gz"
    with gzip.open(source, "wb") as handle:
        handle.write(b"SELECT 1;\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        pg.subprocess, "run",
        lambda cmd, **kwargs: commands.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    code = pg.cmd_restore(types.SimpleNamespace(yes=True, file=str(source), clean=True))

    assert code == 0
    assert commands[0][:3] == ["psql", "--clean", "--if-exists"]
    assert "--set" in commands[0] and "ON_ERROR_STOP=1" in commands[0]
    # 解压出来的临时文件必须删掉，否则磁盘里留着明文全库数据
    assert not list(tmp_path.glob("*.restore.tmp"))
    assert "[restore] 完成" in capsys.readouterr().out


def test_cmd_restore_uses_plain_sql_directly(monkeypatch, tmp_path):
    pg = _import_script("pg_backup")
    monkeypatch.setattr(pg, "_tool", lambda *a, **k: "psql")
    source = tmp_path / "iacp.sql"
    source.write_text("SELECT 1;\n", encoding="utf-8")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        pg.subprocess, "run",
        lambda cmd, **kwargs: commands.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0),
    )

    assert pg.cmd_restore(types.SimpleNamespace(yes=True, file=str(source), clean=False)) == 0
    assert commands[0] == ["psql", "--set", "ON_ERROR_STOP=1", "--file", str(source)]
    assert source.exists()


def test_pg_backup_cli_dispatches_list(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PG_BACKUP_DIR", str(tmp_path))
    (tmp_path / "iacp-x.sql.gz").write_bytes(b"1")
    monkeypatch.setattr(sys, "argv", ["pg_backup.py", "list"])

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS_DIR / "pg_backup.py"), run_name="__main__")

    assert exc.value.code == 0
    assert "iacp-x.sql.gz" in capsys.readouterr().out


# ─── chroma_backup ───────────────────────────────────────────────────


class _FakeCollection:
    def __init__(self, count=0, dims=2):
        self._count = count
        self._dims = dims
        self.upserts: list[dict] = []

    def count(self):
        return self._count

    def get(self, limit=None, offset=0, include=None):
        size = min(limit or 0, max(0, self._count - offset))
        return {
            "ids": [f"id-{offset + i}" for i in range(size)],
            "documents": [f"doc-{offset + i}" for i in range(size)],
            "metadatas": [{"i": offset + i} for i in range(size)],
            "embeddings": [[0.1] * self._dims for _ in range(size)],
        }

    def upsert(self, ids, documents, metadatas, embeddings):
        self.upserts.append(
            {"ids": list(ids), "documents": list(documents),
             "metadatas": list(metadatas), "embeddings": list(embeddings)}
        )
        self._count += len(ids)


class _FakeChromaClient:
    def __init__(self, collection):
        self._collection = collection

    def get_or_create_collection(self, name):
        return self._collection


def test_jsonable_flattens_numpy_like_values():
    chroma = _import_script("chroma_backup")

    class _Vector:
        def tolist(self):
            return [0.5, 0.25]

    value = {"a": _Vector(), "b": (1, {"c": [2]})}

    assert chroma._jsonable(value) == {"a": [0.5, 0.25], "b": [1, {"c": [2]}]}


def test_backup_writes_verifiable_snapshot(monkeypatch, tmp_path, capsys):
    chroma = _import_script("chroma_backup")
    collection = _FakeCollection(count=1200)
    monkeypatch.setattr(chroma, "_client", lambda: _FakeChromaClient(collection))
    out = tmp_path / "backup.json"

    chroma.backup(str(out))

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["count"] == 1200
    assert len(payload["ids"]) == 1200
    # 500 一批：1200 条要分三批取，漏批会静默丢向量
    assert payload["ids"][-1] == "id-1199"
    assert "sha256" in payload
    # 自己产出的快照必须能通过自己的校验
    chroma.verify(str(out))
    assert "backup ok: 1200 vectors" in capsys.readouterr().out


def test_backup_creates_parent_directory(monkeypatch, tmp_path):
    chroma = _import_script("chroma_backup")
    monkeypatch.setattr(
        chroma, "_client", lambda: _FakeChromaClient(_FakeCollection(count=1))
    )
    out = tmp_path / "nested" / "dir" / "backup.json"

    chroma.backup(str(out))

    assert out.is_file()


def test_restore_rejects_tampered_file(monkeypatch, tmp_path):
    chroma = _import_script("chroma_backup")
    snapshot = tmp_path / "backup.json"
    snapshot.write_text(
        json.dumps({"collection": "c", "count": 1, "ids": ["a"], "documents": ["d"],
                    "metadatas": [{}], "embeddings": [[0.1]], "sha256": "deadbeef"}),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="校验失败"):
        chroma.restore(str(snapshot))


def test_restore_requires_force_when_target_not_empty(monkeypatch, tmp_path):
    chroma = _import_script("chroma_backup")
    snapshot = tmp_path / "backup.json"
    monkeypatch.setattr(
        chroma, "_client", lambda: _FakeChromaClient(_FakeCollection(count=1))
    )
    chroma.backup(str(snapshot))

    target = _FakeCollection(count=5)
    monkeypatch.setattr(chroma, "_client", lambda: _FakeChromaClient(target))

    with pytest.raises(SystemExit, match="--force"):
        chroma.restore(str(snapshot))

    assert target.upserts == []


def test_restore_upserts_in_batches(monkeypatch, tmp_path, capsys):
    chroma = _import_script("chroma_backup")
    snapshot = tmp_path / "backup.json"
    monkeypatch.setattr(
        chroma, "_client", lambda: _FakeChromaClient(_FakeCollection(count=1200))
    )
    chroma.backup(str(snapshot))

    target = _FakeCollection(count=5)
    monkeypatch.setattr(chroma, "_client", lambda: _FakeChromaClient(target))

    chroma.restore(str(snapshot), force=True)

    assert [len(batch["ids"]) for batch in target.upserts] == [500, 500, 200]
    assert target.upserts[0]["ids"][0] == "id-0"


def _valid_snapshot() -> dict:
    core = {
        "collection": "iacp_knowledge",
        "count": 2,
        "ids": ["a", "b"],
        "documents": ["x", "y"],
        "metadatas": [{}, {}],
        "embeddings": [[0.1, 0.2], [0.3, 0.4]],
    }
    digest = hashlib.sha256(
        json.dumps(core, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {**core, "sha256": digest}


def test_verify_accepts_consistent_file(tmp_path, capsys):
    chroma = _import_script("chroma_backup")
    snapshot = tmp_path / "ok.json"
    snapshot.write_text(json.dumps(_valid_snapshot()), encoding="utf-8")

    chroma.verify(str(snapshot))

    out = capsys.readouterr().out
    assert "verify ok: 2 vectors" in out
    assert "embedding dim=2" in out


@pytest.mark.parametrize(
    "mutate, message, recompute",
    [
        (lambda d: d.pop("sha256"), "缺少字段: sha256", False),
        (lambda d: d.update(sha256="0" * 64), "sha256 与内容不符", False),
        (lambda d: d.update(count=3), "与声明 count 3 不符", True),
        (lambda d: d.update(documents=["x"]), "documents 数量与 ids 不一致", True),
        (lambda d: d.update(embeddings=[[0.1, 0.2], [0.3]]), "embedding 维度不一致", True),
    ],
)
def test_verify_rejects_broken_snapshots(tmp_path, mutate, message, recompute):
    chroma = _import_script("chroma_backup")
    payload = _valid_snapshot()
    mutate(payload)
    if recompute:
        # 结构类错误要越过校验和检查才看得到，所以按新内容重算摘要
        core = {k: payload[k] for k in ("collection", "count", "ids", "documents",
                                        "metadatas", "embeddings")}
        payload["sha256"] = hashlib.sha256(
            json.dumps(core, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    snapshot = tmp_path / "broken.json"
    snapshot.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(SystemExit, match=message):
        chroma.verify(str(snapshot))


def test_chroma_cli_backup_and_verify(monkeypatch, tmp_path, capsys):
    import chromadb

    collection = _FakeCollection(count=3)
    monkeypatch.setattr(
        chromadb, "PersistentClient", lambda path: _FakeChromaClient(collection)
    )
    out = tmp_path / "cli.json"
    monkeypatch.setattr(
        sys, "argv", ["chroma_backup.py", "backup", "--out", str(out)]
    )

    runpy.run_path(str(SCRIPTS_DIR / "chroma_backup.py"), run_name="__main__")
    assert out.is_file()

    monkeypatch.setattr(sys, "argv", ["chroma_backup.py", "verify", "--in", str(out)])
    runpy.run_path(str(SCRIPTS_DIR / "chroma_backup.py"), run_name="__main__")

    assert "verify ok: 3 vectors" in capsys.readouterr().out


def test_chroma_cli_restore(monkeypatch, tmp_path):
    import chromadb

    source = tmp_path / "snapshot.json"
    source.write_text(json.dumps(_valid_snapshot()), encoding="utf-8")
    target = _FakeCollection(count=0)
    monkeypatch.setattr(
        chromadb, "PersistentClient", lambda path: _FakeChromaClient(target)
    )
    monkeypatch.setattr(
        sys, "argv",
        ["chroma_backup.py", "restore", "--in", str(source), "--force"],
    )

    runpy.run_path(str(SCRIPTS_DIR / "chroma_backup.py"), run_name="__main__")

    assert target.upserts[0]["ids"] == ["a", "b"]


# ─── archive_to_oss ──────────────────────────────────────────────────


class _FakeStorage:
    backend = "oss"


def _prepare_archive(monkeypatch, tmp_path):
    archive = _import_script("archive_to_oss")
    root = tmp_path / "projects"
    (root / "p1").mkdir(parents=True)
    (root / "p2").mkdir()
    (root / "not-a-dir.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(archive, "projects_root", lambda: root)
    monkeypatch.setattr(archive, "build_storage", lambda: _FakeStorage())
    return archive, root


def test_archive_requires_target_argument(monkeypatch, tmp_path, capsys):
    archive, _root = _prepare_archive(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py"])

    assert archive.main() == 2
    assert "usage:" in capsys.readouterr().out.lower()


def test_archive_reports_missing_root(monkeypatch, tmp_path, capsys):
    archive = _import_script("archive_to_oss")
    monkeypatch.setattr(archive, "projects_root", lambda: tmp_path / "absent")
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--all"])

    assert archive.main() == 2
    assert "目录不存在" in capsys.readouterr().out


def test_archive_storage_unavailable(monkeypatch, tmp_path, capsys):
    archive, _root = _prepare_archive(monkeypatch, tmp_path)

    def broken():
        raise archive.StorageError("OSS 未配置")

    monkeypatch.setattr(archive, "build_storage", broken)
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--all"])

    assert archive.main() == 3
    assert "存储后端不可用" in capsys.readouterr().out


def test_archive_dry_run_lists_targets(monkeypatch, tmp_path, capsys):
    archive, _root = _prepare_archive(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--all", "--dry-run"])

    assert archive.main() == 0

    out = capsys.readouterr().out
    assert "[dry-run] 将归档 p1 -> oss:projects/p1.tar.gz" in out
    assert "[dry-run] 将归档 p2 -> oss:projects/p2.tar.gz" in out


def test_archive_uploads_and_reports_failures(monkeypatch, tmp_path, capsys):
    archive, root = _prepare_archive(monkeypatch, tmp_path)

    def fake_archive(path, prefix, storage=None):
        if path.name == "p2":
            raise RuntimeError("network down")
        return types.SimpleNamespace(
            backend="oss", key=f"{prefix}/{path.name}.tar.gz", size=1024, url=""
        )

    monkeypatch.setattr(archive, "archive_directory", fake_archive)
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--all"])

    assert archive.main() == 1, "有失败时必须返回非 0，否则 cron 看不到问题"

    out = capsys.readouterr().out
    assert "OK oss projects/p1.tar.gz 1024B" in out
    assert "FAIL p2: RuntimeError: network down" in out
    assert "完成：成功 1/2" in out


def test_archive_skips_non_directory_target(monkeypatch, tmp_path, capsys):
    archive, _root = _prepare_archive(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--project", "not-a-dir.txt"])

    assert archive.main() == 0

    assert "跳过（不是目录）：not-a-dir.txt" in capsys.readouterr().out


def test_archive_single_project_success(monkeypatch, tmp_path, capsys):
    archive, _root = _prepare_archive(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archive, "archive_directory",
        lambda path, prefix, storage=None: types.SimpleNamespace(
            backend="local", key="projects/p1.tar.gz", size=10, url="file:///x"
        ),
    )
    monkeypatch.setattr(sys, "argv", ["archive_to_oss.py", "--project", "p1"])

    assert archive.main() == 0

    out = capsys.readouterr().out
    assert "OK local projects/p1.tar.gz 10B file:///x" in out
    assert "完成：成功 1/1" in out


def test_archive_cli_guard(monkeypatch, tmp_path, capsys):
    root = tmp_path / "projects"
    (root / "p1").mkdir(parents=True)
    monkeypatch.setattr("app.core.paths.projects_root", lambda: root)
    monkeypatch.setattr("app.services.storage.build_storage", lambda: _FakeStorage())
    monkeypatch.setattr(
        sys, "argv", ["archive_to_oss.py", "--project", "p1", "--dry-run"]
    )

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS_DIR / "archive_to_oss.py"), run_name="__main__")

    assert exc.value.code == 0
    assert "[dry-run] 将归档 p1" in capsys.readouterr().out
