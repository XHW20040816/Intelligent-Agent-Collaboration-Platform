"""ChromaDB 向量库快照 / 恢复 / 保留期。

Chroma 的证据层是本地持久化目录（SQLite + 分片文件），只有"删库重建"
一条路时，定时备份、异机恢复演练、跨节点复制都没有可执行载体。这里把三件事
收敛到一处，供定时任务与灾备脚本共用：

- ``create_snapshot``：在跨进程锁内用 SQLite 在线备份 API 拷贝 ``chroma.sqlite3``
  （直接 copy 一个正在写的 SQLite 会拿到半写状态），其余分片文件逐个复制，
  并写一份 manifest（表行数、文件数、字节数、来源路径）；
- ``restore_snapshot``：把快照原子地还原到目标目录（先写临时目录再替换），
  可在停机窗口里做异机恢复演练；
- ``prune_snapshots``：只保留最近 N 份，避免快照把磁盘吃满。

恢复是破坏性操作：目标目录非空时必须显式 ``overwrite=True``，避免误把手上的
线上库覆盖成一份旧快照。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from app.core.time_utils import iso_utc

DEFAULT_KEEP = 7
SQLITE_NAME = "chroma.sqlite3"
MANIFEST_NAME = "manifest.json"


def _stamp() -> tuple[str, str]:
    """一次取时间，返回（目录名时间戳, ISO 创建时间）。

    目录名与 manifest 的 created_at 必须来自同一时刻：分两次取时间会在
    秒边界上错开，且时间来源单独成函数后测试只需替换这一个点，不必去
    monkeypatch 标准库 time（会把全局 strftime 一起改掉）。
    """
    now = datetime.now().astimezone()
    return now.strftime("%Y%m%d-%H%M%S"), iso_utc(now.replace(microsecond=0))


def _lock(timeout: float = 120.0):
    """复用 RAG 的跨进程锁；锁模块不可用时退化为空上下文。"""
    try:
        from app.core.rag import _cross_process_lock

        return _cross_process_lock(timeout=timeout)
    except Exception:  # pragma: no cover - 独立脚本环境下没有 app 包
        import contextlib

        return contextlib.nullcontext()


def _sqlite_counts(db_file: Path) -> dict:
    counts: dict[str, int] = {}
    conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
    try:
        names = [
            row[0]
            for row in conn.execute(
                "select name from sqlite_master where type='table' order by name"
            )
        ]
        for name in names:
            try:
                # 表名来自 sqlite_master（库内元数据），不是外部输入；仍按 SQLite
                # 标识符规则把双引号转义成两个，表名里含 " 也不会闭合引号越界。
                quoted = str(name).replace('"', '""')
                counts[name] = int(
                    conn.execute(f'select count(*) from "{quoted}"').fetchone()[0]  # nosec B608
                )
            except sqlite3.DatabaseError:  # 视图/虚拟表统计不到就跳过
                continue
    finally:
        conn.close()
    return counts


def _copy_tree(source: Path, dest: Path) -> int:
    """复制除 SQLite 主库之外的分片文件，返回文件数。"""
    files = 0
    for item in source.iterdir():
        if item.name in (SQLITE_NAME, SQLITE_NAME + "-wal", SQLITE_NAME + "-shm"):
            continue
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
            files += sum(1 for _ in target.rglob("*") if _.is_file())
        elif item.is_file():
            shutil.copy2(item, target)
            files += 1
    return files


def _sqlite_backup(source: Path, dest: Path) -> None:
    """在线备份：读事务内把主库拷到目标文件，避免读到半写页。"""
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def create_snapshot(
    source_dir: str | os.PathLike,
    dest_root: str | os.PathLike,
    keep: int = DEFAULT_KEEP,
    note: str = "",
) -> dict:
    """生成一份快照并返回 manifest；返回里的 path 是快照目录。"""
    source = Path(source_dir).resolve()
    if not (source / SQLITE_NAME).exists():
        raise FileNotFoundError(f"不是 Chroma 持久化目录（缺少 {SQLITE_NAME}）: {source}")

    dest_base = Path(dest_root).resolve()
    dest_base.mkdir(parents=True, exist_ok=True)
    name, created_at = _stamp()
    dest = dest_base / name
    suffix = 1
    while dest.exists():
        dest = dest_base / f"{name}-{suffix}"
        suffix += 1
    dest.mkdir(parents=True)

    with _lock():
        _sqlite_backup(source / SQLITE_NAME, dest / SQLITE_NAME)
        files = _copy_tree(source, dest)
        counts = _sqlite_counts(dest / SQLITE_NAME)

    total_bytes = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
    manifest = {
        "created_at": created_at,
        "source": str(source),
        "path": str(dest),
        "note": note,
        "files": files,
        "bytes": total_bytes,
        "tables": counts,
    }
    (dest / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    prune_snapshots(dest_base, keep)
    return manifest


def list_snapshots(dest_root: str | os.PathLike) -> list[dict]:
    base = Path(dest_root)
    if not base.exists():
        return []
    items: list[dict] = []
    for child in sorted(base.iterdir(), reverse=True):
        manifest = child / MANIFEST_NAME
        if not child.is_dir() or not manifest.exists():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        data["path"] = str(child)
        items.append(data)
    return items


def prune_snapshots(dest_root: str | os.PathLike, keep: int = DEFAULT_KEEP) -> list[str]:
    """只保留最近 keep 份；返回被删除的目录。"""
    if keep <= 0:
        return []
    snapshots = list_snapshots(dest_root)
    removed: list[str] = []
    for item in snapshots[keep:]:
        shutil.rmtree(item["path"], ignore_errors=True)
        removed.append(item["path"])
    return removed


def restore_snapshot(
    snapshot_dir: str | os.PathLike,
    target_dir: str | os.PathLike,
    overwrite: bool = False,
) -> dict:
    """把快照还原到目标目录（先写临时目录再替换，避免半还原状态）。"""
    snap = Path(snapshot_dir).resolve()
    target = Path(target_dir).resolve()
    if not (snap / SQLITE_NAME).exists():
        raise FileNotFoundError(f"快照不完整（缺少 {SQLITE_NAME}）: {snap}")
    if target.exists() and any(target.iterdir()) and not overwrite:
        raise FileExistsError(f"目标目录非空，需显式 overwrite=True: {target}")

    staging = target.with_name(target.name + ".restore-tmp")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    shutil.copytree(snap, staging)

    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(staging), str(target))

    counts = _sqlite_counts(target / SQLITE_NAME)
    # 还原后清掉可能残留的跨进程锁：旧锁属于旧库的写者，留着会阻塞恢复后的写入
    lock = Path(target).parent / ".locks" / "chroma.lock"
    try:
        lock.unlink()
    except OSError:
        pass
    return {
        "restored_to": str(target),
        "tables": counts,
        "files": sum(1 for p in target.rglob("*") if p.is_file()),
    }
