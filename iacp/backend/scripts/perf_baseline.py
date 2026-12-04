"""性能基线测量：对本机运行中的后端（默认 http://127.0.0.1:8010）做只读延迟打点。

- 每个端点发 REQUESTS_PER_ENDPOINT 次 GET（并发 CONCURRENCY），统计 p50/p95/max；
- /health 免认证；/api/v1/projects 与 /api/v1/knowledge/stats 用管理员 JWT
  （admin.id 从数据库查 User.role=='admin' 第一条，只 SELECT，不写任何数据）；
- 结果以对齐表格打到 stdout，并追加写入项目根 docs/文档汇编/12_后端性能基线.md
  （不存在则创建，文件头带测量时间与机器口径说明：本机开发环境；每次运行追加一节）；
- 后端不可达时打印 BLOCKED、退出码 1，文档中记录"待运行"。脚本可重复运行。

用法（backend 目录下）::
    $env:PYTHONIOENCODING = "utf-8"
    .\\venv\\Scripts\\python.exe scripts\\perf_baseline.py
"""
from __future__ import annotations

import asyncio
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import httpx  # noqa: E402

BASE_URL = "http://127.0.0.1:8010"
REQUESTS_PER_ENDPOINT = 30
CONCURRENCY = 5
DOC_PATH = BACKEND_ROOT.parent.parent / "docs" / "文档汇编" / "12_后端性能基线.md"
TZ_LOCAL = timezone(timedelta(hours=8))

DOC_HEADER = """\
# 后端性能基线（perf baseline）

- 机器口径说明：本机开发环境（Windows，uvicorn + 本机 PostgreSQL + Redis）；
- 数据由 `scripts/perf_baseline.py` 生成：每个端点 30 次只读 GET（并发 5），
  统计 p50 / p95 / max 延迟（毫秒，含响应体读取）；
- 每次运行在文件末尾追加一节，不做覆盖；脚本不写数据库。
"""

BLOCKED_NOTE = "- **BLOCKED：后端 127.0.0.1:8010 不可达，本次未采样，待运行。**\n"


def percentile(sorted_values: list[float], pct: float) -> float:
    """线性插值百分位（与 numpy 默认一致），入参需已升序排序。"""
    if not sorted_values:
        return float("nan")
    k = (len(sorted_values) - 1) * pct / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return sorted_values[int(k)]
    return sorted_values[lo] * (hi - k) + sorted_values[hi] * (k - lo)


async def get_admin_id() -> str:
    """只读查询：数据库中第一个 admin 的 id。"""
    from sqlalchemy import select

    from app.db import async_session
    from app.models.user import User

    async with async_session() as session:
        row = (
            await session.execute(
                select(User.id)
                .where(User.role == "admin")
                .order_by(User.created_at, User.id)
                .limit(1)
            )
        ).first()
    if row is None:
        raise RuntimeError("数据库中不存在 role=='admin' 的用户")
    return str(row[0])


async def probe(client: httpx.AsyncClient, path: str, headers: dict) -> tuple[bool, str]:
    """连通性/鉴权预检：只打一次，返回 (ok, 说明)。"""
    try:
        resp = await client.get(path, headers=headers)
    except Exception as exc:
        return False, f"请求异常: {exc}"
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}: {resp.text[:120]}"
    return True, "ok"


async def hammer(
    client: httpx.AsyncClient, path: str, headers: dict
) -> tuple[list[float], dict[int, int], int]:
    """并发 5 打 REQUESTS_PER_ENDPOINT 次，返回 (延迟ms列表, 状态码分布, 异常数)。"""
    semaphore = asyncio.Semaphore(CONCURRENCY)
    latencies: list[float] = []
    status_counts: dict[int, int] = {}
    errors = 0

    async def one() -> None:
        nonlocal errors
        async with semaphore:
            try:
                resp = await client.get(path, headers=headers)
                status_counts[resp.status_code] = status_counts.get(resp.status_code, 0) + 1
                if resp.status_code == 200:
                    latencies.append(resp.elapsed.total_seconds() * 1000.0)
            except Exception:
                errors += 1

    await asyncio.gather(*(one() for _ in range(REQUESTS_PER_ENDPOINT)))
    latencies.sort()
    return latencies, status_counts, errors


def summarize_rows(results: list[dict]) -> tuple[list[str], list[str]]:
    """生成 stdout 对齐表格与 markdown 表格行。"""
    header = (
        f"{'端点':<40} {'样本':>4} {'失败':>4} {'p50(ms)':>10} {'p95(ms)':>10} {'max(ms)':>10}"
    )
    stdout_lines = [header, "-" * len(header)]
    md_lines = ["| 端点 | 样本数 | 失败数 | p50 (ms) | p95 (ms) | max (ms) |",
                "|---|---|---|---|---|---|"]
    for r in results:
        lat = r["latencies"]
        if lat:
            p50 = percentile(lat, 50)
            p95 = percentile(lat, 95)
            mx = lat[-1]
            nums = f"{p50:>10.1f} {p95:>10.1f} {mx:>10.1f}"
            md_row = (f"| {r['label']} | {len(lat)} | {r['errors'] + sum(v for k, v in r['status'].items() if k != 200)} "
                      f"| {p50:.1f} | {p95:.1f} | {mx:.1f} |")
        else:
            nums = f"{'-':>10} {'-':>10} {'-':>10}"
            md_row = f"| {r['label']} | 0 | {r['errors']} | - | - | - |"
        failed = r["errors"] + sum(v for k, v in r["status"].items() if k != 200)
        stdout_lines.append(f"{r['label']:<40} {len(lat):>4} {failed:>4} {nums}")
        status_detail = " ".join(f"{k}x{v}" for k, v in sorted(r["status"].items())) or "-"
        stdout_lines.append(f"{'  状态码':<42} {status_detail}")
        md_lines.append(md_row)
    return stdout_lines, md_lines


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    now = datetime.now(TZ_LOCAL)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S UTC+8")

    headers: dict = {}
    async with httpx.AsyncClient(
        base_url=BASE_URL, timeout=30.0, limits=httpx.Limits(max_connections=CONCURRENCY + 2)
    ) as client:
        ok, msg = await probe(client, "/health", {})
        if not ok:
            print(f"BLOCKED: 后端 {BASE_URL} 不可达（/health: {msg}）")
            DOC_PATH.parent.mkdir(parents=True, exist_ok=True)
            section = f"\n## {stamp}\n\n" + BLOCKED_NOTE
            _append_doc(section)
            print(f"已在 {DOC_PATH} 记录『待运行』。")
            return 1

        admin_id = await get_admin_id()
        token = None
        if admin_id:
            from app.core import jwt_keys

            token = jwt_keys.encode({"sub": admin_id, "type": "access", "role": "admin"})
            headers = {"Authorization": f"Bearer {token}"}
            print(f"已生成管理员 JWT（sub={admin_id}）")

        # 预检认证端点，避免带着坏 token 打满 30 次
        for path in ("/api/v1/projects?page=1&page_size=10", "/api/v1/knowledge/stats"):
            ok, msg = await probe(client, path, headers)
            if not ok:
                print(f"BLOCKED: 预检失败 {path} -> {msg}")
                DOC_PATH.parent.mkdir(parents=True, exist_ok=True)
                _append_doc(f"\n## {stamp}\n\n- **BLOCKED：{path} 预检失败（{msg}），待运行。**\n")
                return 1

        targets = [
            ("GET /health", "/health", {}),
            ("GET /api/v1/projects?page=1&page_size=10",
             "/api/v1/projects?page=1&page_size=10", headers),
            ("GET /api/v1/knowledge/stats", "/api/v1/knowledge/stats", headers),
        ]
        results: list[dict] = []
        for label, path, hdrs in targets:
            await probe(client, path, hdrs)  # 预热连接，不计数
            latencies, status, errors = await hammer(client, path, hdrs)
            results.append({"label": label, "latencies": latencies, "status": status,
                            "errors": errors})

    stdout_lines, md_lines = summarize_rows(results)
    print(f"\n性能基线 @{BASE_URL}  {stamp}  （每端点 {REQUESTS_PER_ENDPOINT} 次，并发 {CONCURRENCY}）")
    print("\n".join(stdout_lines))

    section = (
        f"\n## {stamp}\n\n"
        f"- 基线地址：{BASE_URL}；每端点 {REQUESTS_PER_ENDPOINT} 次只读 GET，并发 {CONCURRENCY}；"
        "延迟单位毫秒（p50/p95 为线性插值百分位）。\n\n"
        + "\n".join(md_lines)
        + "\n"
    )
    _append_doc(section)
    print(f"\n已追加写入 {DOC_PATH}")
    return 0


def _append_doc(section: str) -> None:
    DOC_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not DOC_PATH.exists():
        DOC_PATH.write_text(DOC_HEADER, encoding="utf-8")
    with open(DOC_PATH, "a", encoding="utf-8") as f:
        f.write(section)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
