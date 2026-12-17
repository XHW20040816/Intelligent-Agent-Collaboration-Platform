"""恢复演练：把 PostgreSQL 备份恢复到隔离库，并逐项校验"恢复后能不能用"。

与 ``pg_backup.py restore`` 的区别：那个只负责把 dump 灌回去，本脚本负责
**证明恢复结果完整**，并把每一步写进演练报告（供文档引用）：

1. 目标库必须是隔离库（库名含 drill/restore/scratch/tmp/verify/test，且不能与
   源库同 host:port/db）——演练脚本绝不允许覆盖生产/开发库；
2. 恢复到目标库后用 Alembic 版本、核心表行数、审计哈希链三项比对源库；
3. 任一断言失败退出码 1；``--json-out`` 留档。

用法（在 iacp/backend 下）::

    python scripts/pg_backup.py backup                      # 源库导出
    python scripts/restore_drill.py --latest ^
        --target-url postgresql://postgres:postgres@localhost:5432/iacp_drill ^
        --json-out backups/drill-20261211.json

"异机"演练时把 dump 复制到另一台机器，``--target-url`` 指向那台机器上的
隔离库即可；同宿主另起实例只能表述为"隔离实例演练"，不能写成异机恢复。
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.pg_backup import _apply_pg_env, _backup_dir, _tool  # noqa: E402

CORE_TABLES = (
    "users",
    "projects",
    "intents",
    "tasks",
    "subtasks",
    "knowledge_articles",
    "audit_logs",
)
SCRATCH_HINTS = ("drill", "restore", "scratch", "tmp", "verify", "test")


def _parts(url: str) -> dict:
    """解析数据库 URL（SQLAlchemy 的 +asyncpg 不是 libpq 能识别的 scheme）。"""
    raw = (url or os.getenv("DATABASE_URL") or "").replace(
        "postgresql+asyncpg://", "postgresql://"
    )
    parsed = urlparse(raw)
    return {
        "host": parsed.hostname or "localhost",
        "port": str(parsed.port or 5432),
        "user": unquote(parsed.username or "postgres"),
        "password": unquote(parsed.password or ""),
        "dbname": (parsed.path or "/iacp").lstrip("/"),
    }


def _psql() -> str:
    return _tool(
        "psql",
        "PG_RESTORE_PSQL",
        r"C:\Program Files\PostgreSQL\17\bin\psql.exe" if os.name == "nt" else None,
    )


def pick_dump(path: str | None, latest: bool) -> Path:
    """选 dump：显式路径优先，``--latest`` 取备份目录里最新的一个。"""
    if path:
        dump = Path(path)
        if not dump.exists():
            raise FileNotFoundError(f"备份文件不存在: {dump}")
        return dump
    if not latest:
        raise ValueError("必须指定 --dump 或 --latest")
    candidates = sorted(_backup_dir().glob("iacp-*.sql.gz"))
    if not candidates:
        raise FileNotFoundError(f"{_backup_dir()} 下没有 iacp-*.sql.gz 备份")
    return candidates[-1]


def assert_scratch_target(target: dict, source: dict, force: bool = False) -> None:
    """拒绝把演练目标指向源库；库名也不允许看起来像业务库。"""
    same = (
        target["host"] == source["host"]
        and target["port"] == source["port"]
        and target["dbname"] == source["dbname"]
    )
    if same:
        raise ValueError("目标库与源库是同一个库，拒绝演练（会覆盖真实数据）")
    if not force and not any(hint in target["dbname"].lower() for hint in SCRATCH_HINTS):
        raise ValueError(
            "目标库名不含隔离标识（"
            + "/".join(SCRATCH_HINTS)
            + "），确认是演练库请加 --force"
        )


def _sql_quote(value: str) -> str:
    return value.replace("'", "''")


def ensure_database(psql: str, target: dict, recreate: bool = False) -> dict:
    """确保目标库存在。``recreate`` 时先删再建，保证重复演练不撞已有表。

    是否已存在用系统表查询判断，而不是匹配 CREATE DATABASE 的报错文案：
    PostgreSQL 的错误信息随 locale 变化（中文实例是"已经存在"），靠文案判断
    在非英文环境会直接误判。
    """
    admin = dict(target, dbname="postgres")
    dbname = target["dbname"]
    # 库名不是外部输入（来自演练配置），且 _sql_quote 已把单引号转义成两个，
    # 字符串拼接层面的注入面到此为止；psql 不接受绑定参数，只能走字面量。
    exists = subprocess.run(
        [
            psql,
            "-t",
            "-A",
            "-c",
            f"SELECT 1 FROM pg_database WHERE datname = '{_sql_quote(dbname)}'",  # nosec B608
        ],
        env=_apply_pg_env(admin),
        capture_output=True,
        text=True,
    )
    if exists.returncode != 0:
        raise RuntimeError(f"查询演练库失败: {(exists.stderr or '').strip()[:500]}")
    present = (exists.stdout or "").strip() == "1"

    if present and not recreate:
        return {"created": False, "recreated": False}
    if present and recreate:
        dropped = subprocess.run(
            [psql, "--set", "ON_ERROR_STOP=1", "-c", f'DROP DATABASE IF EXISTS "{dbname}"'],
            env=_apply_pg_env(admin),
            capture_output=True,
            text=True,
        )
        if dropped.returncode != 0:
            raise RuntimeError(f"删除旧演练库失败: {(dropped.stderr or '').strip()[:500]}")

    created = subprocess.run(
        [psql, "--set", "ON_ERROR_STOP=1", "-c", f'CREATE DATABASE "{dbname}"'],
        env=_apply_pg_env(admin),
        capture_output=True,
        text=True,
    )
    if created.returncode != 0:
        raise RuntimeError(f"创建演练库失败: {(created.stderr or '').strip()[:500]}")
    return {"created": True, "recreated": present}


def restore(psql: str, dump: Path, target: dict) -> None:
    """把 .sql.gz 流式送进 psql。

    不能把 ``gzip.open`` 的文件对象直接当 ``stdin=`` 传给 subprocess：
    ``GzipFile.fileno()`` 暴露的是**压缩文件**的描述符，子进程读到的会是
    gzip 字节（实测 psql 报 "无效的 UTF8 编码字节顺序: 0x8b"）。这里用
    Popen 按块解压写入 stdin，GB 级 dump 也不会整份读进内存。
    """
    cmd = [psql, "--set", "ON_ERROR_STOP=1", "-q"]
    with tempfile.TemporaryFile() as errfile:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=errfile,
            env=_apply_pg_env(target),
        )
        try:
            with gzip.open(dump, "rb") as src:
                shutil.copyfileobj(src, proc.stdin, length=1 << 20)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            # psql 提前退出（SQL 报错）时写管道会失败，真实原因在 stderr 里
            pass
        code = proc.wait()
        errfile.seek(0)
        detail = errfile.read().decode("utf-8", "replace")
    if code != 0:
        raise RuntimeError(f"psql 恢复失败: {detail.strip()[:800]}")


async def _collect(url: str, tables: tuple[str, ...]) -> tuple[str, dict]:
    """读取一个库的 Alembic 版本与核心表行数。"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            version = (
                await conn.execute(text("select version_num from alembic_version"))
            ).scalar() or ""
            counts = {}
            for table in tables:
                # 表名来自本文件的 CORE_TABLES 常量（源码内的固定元组），不接受外部输入
                counts[table] = int(
                    (await conn.execute(text(f'select count(*) from "{table}"'))).scalar() or 0  # nosec B608
                )
        return str(version), counts
    finally:
        await engine.dispose()


async def _audit_chain(target_url: str) -> dict:
    """在恢复后的库上重放审计哈希链。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.services.audit_chain import verify

    engine = create_async_engine(target_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            return await verify(db)
    finally:
        await engine.dispose()


def _async_url(url: str) -> str:
    """校验阶段走 SQLAlchemy async 引擎，URL 必须是 asyncpg 驱动。"""
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


async def verify(target_url: str, source_url: str, tables: tuple[str, ...]) -> dict:
    """恢复结果校验：版本一致 → 行数一致 → 审计链完整。"""
    target_url, source_url = _async_url(target_url), _async_url(source_url)
    target_version, target_counts = await _collect(target_url, tables)
    source_version, source_counts = await _collect(source_url, tables)
    chain = await _audit_chain(target_url)

    rows = {
        table: {
            "source": source_counts.get(table, 0),
            "target": target_counts.get(table, 0),
            "ok": source_counts.get(table, 0) == target_counts.get(table, 0),
        }
        for table in tables
    }
    version_ok = target_version == source_version
    rows_ok = all(item["ok"] for item in rows.values())
    return {
        "alembic_version": {
            "source": source_version,
            "target": target_version,
            "ok": version_ok,
        },
        "rows": rows,
        "audit_chain": chain,
        "ok": version_ok and rows_ok and bool(chain.get("valid")),
    }


def run_drill(args: argparse.Namespace) -> dict:
    """执行一次演练，返回可写入 JSON 的报告（不负责退出码）。"""
    source_url = args.source_url or os.getenv("DATABASE_URL") or ""
    target_url = args.target_url

    report: dict = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "source": _redact(source_url),
        "target": _redact(target_url),
        "steps": [],
        "ok": False,
    }

    def _step(name: str, func) -> bool:
        started = time.perf_counter()
        try:
            detail = func()
            report["steps"].append(
                {
                    "name": name,
                    "status": "PASS",
                    "detail": detail,
                    "elapsed_s": round(time.perf_counter() - started, 3),
                }
            )
            return True
        except Exception as exc:  # noqa: BLE001 - 演练失败要落报告，不能直接抛
            report["steps"].append(
                {
                    "name": name,
                    "status": "FAIL",
                    "detail": str(exc)[:800],
                    "elapsed_s": round(time.perf_counter() - started, 3),
                }
            )
            return False

    dump = pick_dump(args.dump, args.latest)
    report["dump"] = {"path": str(dump), "size_mb": round(dump.stat().st_size / 1048576, 2)}
    target_parts = _parts(target_url)
    source_parts = _parts(source_url)

    if not _step(
        "target_is_isolated",
        lambda: _assert_and_describe(target_parts, source_parts, args.force),
    ):
        return report

    psql = _psql()
    if not _step(
        "ensure_database",
        lambda: ensure_database(psql, target_parts, recreate=args.recreate),
    ):
        return report
    if not _step("restore", lambda: _do_restore(psql, dump, target_parts)):
        return report

    started = time.perf_counter()
    try:
        result = asyncio.run(verify(target_url, source_url, CORE_TABLES))
        detail = result
        status = "PASS" if result["ok"] else "FAIL"
    except Exception as exc:  # noqa: BLE001
        result = {}
        detail = str(exc)[:800]
        status = "FAIL"
    report["steps"].append(
        {
            "name": "verify",
            "status": status,
            "detail": detail,
            "elapsed_s": round(time.perf_counter() - started, 3),
        }
    )
    report["verification"] = result
    report["ok"] = status == "PASS"
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report


def _redact(url: str) -> str:
    """报告里不留密码：只替换 userinfo 里的口令部分。

    早期实现是 ``url.replace(password, "***")``，当口令与 scheme/用户名里的子串
    相同时会把它们一起打掉——口令为 ``postgres`` 时 ``postgresql://`` 会变成
    ``***ql://``，报告直接不可读。这里只动 ``user:password@`` 里的 password。
    空口令必须原样返回，否则会把整串打散。
    """
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    userinfo, host = rest.rsplit("@", 1)
    if ":" not in userinfo:
        return url
    return f"{scheme}://{userinfo.split(':', 1)[0]}:***@{host}"


def _assert_and_describe(target: dict, source: dict, force: bool) -> dict:
    assert_scratch_target(target, source, force)
    return {"target_db": target["dbname"], "source_db": source["dbname"]}


def _do_restore(psql: str, dump: Path, target: dict) -> dict:
    restore(psql, dump, target)
    return {"dump": dump.name, "target_db": target["dbname"]}


def _print_report(report: dict) -> None:
    for step in report["steps"]:
        print(f"[{step['status']}] {step['name']} ({step['elapsed_s']}s) {step['detail']}")
    verification = report.get("verification") or {}
    if verification:
        version = verification.get("alembic_version", {})
        print(f"alembic: source={version.get('source')} target={version.get('target')}")
        for table, item in (verification.get("rows") or {}).items():
            flag = "OK" if item["ok"] else "MISMATCH"
            print(f"  {table}: source={item['source']} target={item['target']} {flag}")
        chain = verification.get("audit_chain") or {}
        print(f"audit_chain: valid={chain.get('valid')} checked={chain.get('checked')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PostgreSQL 恢复演练（隔离库 + 完整性校验）")
    parser.add_argument("--dump", default="", help=".sql/.sql.gz 备份路径")
    parser.add_argument("--latest", action="store_true", help="使用备份目录里最新的 dump")
    parser.add_argument("--target-url", required=True, help="演练用的隔离库连接串")
    parser.add_argument("--source-url", default="", help="源库连接串，默认 DATABASE_URL")
    parser.add_argument("--force", action="store_true", help="允许库名不含隔离标识")
    parser.add_argument("--recreate", action="store_true",
                        help="先删再建演练库（重复演练时必须，否则会撞已有表）")
    parser.add_argument("--json-out", default="", help="演练报告写入的 JSON 路径")
    args = parser.parse_args(argv)

    try:
        report = run_drill(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"BLOCKED: {exc}")
        return 2

    _print_report(report)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告已写入 {args.json_out}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
