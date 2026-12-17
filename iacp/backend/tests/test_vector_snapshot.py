"""向量库物理快照：在线备份、manifest、保留期裁剪与目录级恢复。"""
import json
import sqlite3
from pathlib import Path

import pytest

from app.services import vector_snapshot


def _make_chroma_dir(root):
    """最小可用的 Chroma 持久化目录：一个 SQLite 主库 + 一个分片文件。"""
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(root / "chroma.sqlite3"))
    try:
        conn.execute("create table collections (id text primary key, name text)")
        conn.execute("create table embeddings (id integer primary key, collection text)")
        conn.executemany(
            "insert into collections (id, name) values (?, ?)",
            [("c1", "iacp_knowledge"), ("c2", "iacp_evidence")],
        )
        conn.executemany(
            "insert into embeddings (collection) values (?)",
            [("c1",)] * 5 + [("c2",)] * 3,
        )
        conn.commit()
    finally:
        conn.close()
    (root / "seg-1").mkdir()
    (root / "seg-1" / "data.bin").write_bytes(b"vector-data")
    return root


def test_create_snapshot_writes_manifest_and_counts(tmp_path):
    source = _make_chroma_dir(tmp_path / "chroma_db")
    manifest = vector_snapshot.create_snapshot(
        source, tmp_path / "backups", keep=3, note="unit-test"
    )
    root = tmp_path / "backups"
    snap = Path(manifest["path"])
    # manifest 跟随快照目录存放，避免多份快照互相覆盖同一份清单
    assert snap.parent == root.resolve()
    assert (snap / "manifest.json").exists()
    saved = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    assert saved["tables"]["collections"] == 2
    assert saved["tables"]["embeddings"] == 8
    assert saved["files"] >= 1  # 分片目录里的文件（主库单独走 SQLite 在线备份，不计入）
    assert saved["note"] == "unit-test"
    assert (snap / "seg-1" / "data.bin").read_bytes() == b"vector-data"
    listed = vector_snapshot.list_snapshots(root)
    assert len(listed) == 1
    assert listed[0]["path"] == str(snap)


def test_prune_keeps_latest_n(tmp_path, monkeypatch):
    source = _make_chroma_dir(tmp_path / "chroma_db")
    root = tmp_path / "backups"
    # 固定时间戳，保证快照目录名有序；只替换快照自己的取时函数，
    # 不去改标准库 time（会连带影响其他用例）
    stamps = iter(
        [
            ("20260101-010101", "2026-01-01T01:01:01+08:00"),
            ("20260102-010101", "2026-01-02T01:01:01+08:00"),
            ("20260103-010101", "2026-01-03T01:01:01+08:00"),
        ]
    )
    monkeypatch.setattr(vector_snapshot, "_stamp", lambda: next(stamps))
    for keep in (10, 10, 3):
        vector_snapshot.create_snapshot(source, root, keep=keep)

    assert len(vector_snapshot.list_snapshots(root)) == 3
    removed = vector_snapshot.prune_snapshots(root, keep=2)
    assert len(removed) == 1
    remaining = [json.loads((p / "manifest.json").read_text(encoding="utf-8"))["created_at"]
                 for p in root.iterdir() if (p / "manifest.json").exists()]
    assert len(remaining) == 2


def test_restore_snapshot_replaces_target_and_clears_stale_lock(tmp_path):
    source = _make_chroma_dir(tmp_path / "chroma_db")
    manifest = vector_snapshot.create_snapshot(source, tmp_path / "backups")

    target = tmp_path / "restored"
    target.mkdir()
    (target / "stale.txt").write_text("old", encoding="utf-8")
    locks = tmp_path / ".locks"
    locks.mkdir()
    (locks / "chroma.lock").write_text("123", encoding="utf-8")

    with pytest.raises(FileExistsError):
        vector_snapshot.restore_snapshot(manifest["path"], target)

    result = vector_snapshot.restore_snapshot(manifest["path"], target, overwrite=True)
    assert result["tables"]["embeddings"] == 8
    assert not (target / "stale.txt").exists()
    assert not (locks / "chroma.lock").exists()
    assert (target / "seg-1" / "data.bin").exists()


def test_restore_rejects_incomplete_snapshot(tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    with pytest.raises(FileNotFoundError):
        vector_snapshot.restore_snapshot(broken, tmp_path / "target")


def test_create_snapshot_rejects_non_chroma_dir(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        vector_snapshot.create_snapshot(empty, tmp_path / "backups")
