"""PostgreSQL 逻辑备份与恢复。

用法（在 iacp/backend 下）：
    python scripts/pg_backup.py backup
    python scripts/pg_backup.py list
    python scripts/pg_backup.py restore backups/iacp-20261202-120000.sql.gz --yes

环境变量：
    DATABASE_URL   默认读取 app.config.settings.database_url
    PG_DUMP        可选，pg_dump 绝对路径（Windows 不在 PATH 时使用）
    PG_RESTORE_PSQL 可选，psql 绝对路径
    PG_BACKUP_DIR  可选，默认 backend/backups/pg
    PG_BACKUP_KEEP_DAYS 可选，默认 7 天

备份为 plain SQL 再 gzip，恢复用 psql 执行；脚本不会自动删除超过保留期的
文件以外的任何数据，restore 必须显式传 --yes。
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "backups" / "pg"


def _db_parts() -> dict:
    raw = os.getenv("DATABASE_URL", settings.database_url)
    # SQLAlchemy 的 postgresql+asyncpg:// 不是 libpq 能识别的 scheme
    raw = raw.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(raw)
    return {
        "host": parsed.hostname or "localhost",
        "port": str(parsed.port or 5432),
        "user": unquote(parsed.username or "postgres"),
        "password": unquote(parsed.password or ""),
        "dbname": (parsed.path or "/iacp").lstrip("/"),
    }


def _tool(name: str, env_key: str, fallback: str | None = None) -> str:
    explicit = os.getenv(env_key, "").strip()
    if explicit:
        return explicit
    found = shutil.which(name)
    if found:
        return found
    if fallback and Path(fallback).exists():
        return fallback
    raise SystemExit(
        f"找不到 {name}。请把 PostgreSQL bin 加入 PATH，或设置 {env_key}=<绝对路径>"
    )


def _apply_pg_env(parts: dict) -> dict:
    env = os.environ.copy()
    env["PGHOST"] = parts["host"]
    env["PGPORT"] = parts["port"]
    env["PGUSER"] = parts["user"]
    env["PGDATABASE"] = parts["dbname"]
    if parts["password"]:
        env["PGPASSWORD"] = parts["password"]
    return env


def _backup_dir() -> Path:
    path = Path(os.getenv("PG_BACKUP_DIR", str(DEFAULT_DIR)))
    path.mkdir(parents=True, exist_ok=True)
    return path


def cmd_backup(args) -> int:
    parts = _db_parts()
    pg_dump = _tool(
        "pg_dump", "PG_DUMP",
        r"C:\Program Files\PostgreSQL\17\bin\pg_dump.exe" if os.name == "nt" else None,
    )
    out_dir = _backup_dir()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    sql_path = out_dir / f"iacp-{stamp}.sql"
    gz_path = out_dir / f"iacp-{stamp}.sql.gz"
    cmd = [
        pg_dump, "--no-owner", "--no-privileges", "--encoding=UTF8",
        "--format=plain", "--file", str(sql_path),
    ]
    print(f"[backup] {parts['host']}:{parts['port']}/{parts['dbname']} -> {gz_path}")
    subprocess.run(cmd, env=_apply_pg_env(parts), check=True)
    with open(sql_path, "rb") as src, gzip.open(gz_path, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    sql_path.unlink(missing_ok=True)
    print(f"[backup] 完成：{gz_path} ({gz_path.stat().st_size} bytes)")

    keep = int(os.getenv("PG_BACKUP_KEEP_DAYS", "7"))
    if keep > 0:
        cutoff = time.time() - keep * 86400
        for old in out_dir.glob("iacp-*.sql.gz"):
            if old.stat().st_mtime < cutoff:
                old.unlink()
                print(f"[backup] 清理过期备份：{old.name}")
    return 0


def cmd_list(args) -> int:
    for path in sorted(_backup_dir().glob("iacp-*.sql.gz")):
        print(f"{path.name}\t{path.stat().st_size} bytes")
    return 0


def cmd_restore(args) -> int:
    if not args.yes:
        print("恢复会覆盖目标库中的同名对象，确认请加 --yes", file=sys.stderr)
        return 2
    src = Path(args.file)
    if not src.exists():
        print(f"备份文件不存在: {src}", file=sys.stderr)
        return 2
    parts = _db_parts()
    psql = _tool(
        "psql", "PG_RESTORE_PSQL",
        r"C:\Program Files\PostgreSQL\17\bin\psql.exe" if os.name == "nt" else None,
    )
    tmp = src.with_suffix("") if src.suffix == ".gz" else src
    if src.suffix == ".gz":
        tmp = src.with_name(src.name[:-3] + ".restore.tmp")
        with gzip.open(src, "rb") as f_in, open(tmp, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
    try:
        cmd = [psql, "--set", "ON_ERROR_STOP=1", "--file", str(tmp)]
        if args.clean:
            cmd[1:1] = ["--clean", "--if-exists"]
        print(f"[restore] {src} -> {parts['host']}:{parts['port']}/{parts['dbname']}")
        subprocess.run(cmd, env=_apply_pg_env(parts), check=True)
    finally:
        if src.suffix == ".gz":
            tmp.unlink(missing_ok=True)
    print("[restore] 完成")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="IACP PostgreSQL 备份/恢复")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup", help="执行一次 pg_dump 并 gzip").set_defaults(func=cmd_backup)
    sub.add_parser("list", help="列出已有备份").set_defaults(func=cmd_list)
    restore = sub.add_parser("restore", help="从 .sql/.sql.gz 恢复")
    restore.add_argument("file")
    restore.add_argument("--yes", action="store_true", help="确认覆盖目标库")
    restore.add_argument("--clean", action="store_true", help="先 DROP 再重建对象")
    restore.set_defaults(func=cmd_restore)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
