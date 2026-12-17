"""全局测试夹具。

单元测试不触发真实 Docker 调用（探测守护进程、构建镜像）：把容器隔离
固定为 off。容器行为本身由 test_round32 里打桩的用例覆盖。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

# 测试库隔离：显式提供 TEST_DATABASE_URL / TEST_REDIS_URL 时优先使用，
# 避免测试直接读写开发/生产库。未提供时保持原有行为，避免破坏本地流程。
# Windows 上把 localhost 换成 127.0.0.1：redis 每次新建连接都要做 IPv6→IPv4
# 回退解析，实测单次约 2s；而"清提交配额"夹具每个用例都会连一次 Redis，
# 写成 localhost 会让整个套件慢 2–3 倍（16 个用例 67s → 25s）。
for _var in ("TEST_DATABASE_URL", "TEST_REDIS_URL"):
    _val = os.environ.get(_var)
    if _val and "//localhost" in _val:
        os.environ[_var] = _val.replace("//localhost", "//127.0.0.1")
if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
if os.environ.get("TEST_REDIS_URL"):
    os.environ["REDIS_URL"] = os.environ["TEST_REDIS_URL"]

# 测试不依赖外网：HuggingFace 模型加载只走本地缓存。否则网络不可用时，
# SentenceTransformer 的元数据检查会无限挂起（模型已在本地 HF 缓存）。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

# 测试产物隔离：项目文件与上传分片都落到系统临时目录，避免每次跑测试都往
# backend/uploads/projects 里堆几百个 UUID 目录（真实演示数据也会被混在一起，
# 事后分不清哪些是测试垃圾）。模块级 PROJECTS_DIR 在 import 时求值，因此必须
# 在导入 app 之前设好；setdefault 保留外部显式指定的能力。
_TEST_ARTIFACT_ROOT = tempfile.mkdtemp(prefix="iacp-test-artifacts-")
os.environ.setdefault("IACP_PROJECTS_ROOT", str(Path(_TEST_ARTIFACT_ROOT) / "projects"))
os.environ.setdefault("IACP_UPLOADS_ROOT", _TEST_ARTIFACT_ROOT)

from app.config import settings


@pytest.fixture(scope="session", autouse=True)
def _require_isolated_test_env():
    """任何环境都禁止用非测试库跑测试（生产与本地一致）。

    在服务器上"顺手跑一次 pytest"是真实场景。只有生产 fail-fast、
    本地只是 warning 时，测试照样往开发库写数据，故统一 fail-fast；
    仅在明确知情并临时排查时可显式设 ALLOW_NON_ISOLATED_TESTS=1。
    """
    if os.environ.get("TEST_DATABASE_URL"):
        return
    db_name = (settings.database_url or "").rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" in db_name.lower():
        return
    if os.environ.get("ALLOW_NON_ISOLATED_TESTS"):
        warnings.warn(
            f"已显式允许在非测试库上运行测试（当前 {db_name!r}），可能污染数据",
            stacklevel=1,
        )
        return
    pytest.fail(
        f"禁止在非测试库上运行测试（当前 {db_name!r}）；"
        "请设置 TEST_DATABASE_URL / TEST_REDIS_URL。"
        "仅明确知情时可临时设 ALLOW_NON_ISOLATED_TESTS=1。",
        pytrace=False,
    )


@pytest.fixture(scope="session", autouse=True)
def _ensure_test_schema(_require_isolated_test_env):
    """测试库先迁移到 head，避免"缺表 → 几百个 error"掩盖真实失败。

    只对名字含 test 的库自动迁移；显式 ALLOW_NON_ISOLATED_TESTS=1 时绝不
    改动非测试库。迁移失败时给出明确命令与 stderr，而不是让每个用例各自报错。
    """
    db_url = os.environ.get("TEST_DATABASE_URL") or settings.database_url
    db_name = urlparse(db_url).path.lstrip("/")
    if "test" not in db_name.lower():
        warnings.warn(
            f"跳过自动迁移：当前库 {db_name!r} 不是测试库；请手动执行 alembic upgrade head",
            stacklevel=1,
        )
        return

    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    # alembic env.py 读取 DATABASE_URL；显式覆盖，避免 .env 把测试库指回开发库
    env["DATABASE_URL"] = db_url
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-3000:]
        pytest.fail(
            "测试库迁移失败，请先修复迁移后再跑测试。\n"
            f"命令：cd {backend_dir} && python -m alembic upgrade head\n"
            f"{detail}",
            pytrace=False,
        )


async def _truncate_test_tables(db_url: str) -> None:
    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            names = [
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "select tablename from pg_tables "
                            "where schemaname='public' and tablename <> 'alembic_version'"
                        )
                    )
                ).all()
            ]
            if names:
                joined = ", ".join(f'"{n}"' for n in names)
                await conn.execute(text(f"TRUNCATE {joined} RESTART IDENTITY CASCADE"))
    finally:
        await engine.dispose()


async def _flush_test_redis(redis_url: str) -> None:
    client = aioredis.from_url(redis_url, protocol=2)
    try:
        await client.flushdb()
    finally:
        await client.aclose()


@pytest.fixture(scope="session", autouse=True)
def _reset_volatile_state(_ensure_test_schema):
    """会话开始清空业务表与测试 Redis，消除"上一次运行"的残留。

    实测踩过：上一次运行遗留的禁用 admin、历史 agent 行、旧 upload 记录，
    会让下一次全量成片报 401 / 计数不一致，而清库后只剩真实的那 1 个偶发
    失败。测试数据只应由当前会话创建。

    只在确认是测试库时执行；Redis 仅在显式提供 TEST_REDIS_URL 时清空，
    避免误伤开发库/开发 Redis。
    """
    db_url = os.environ.get("TEST_DATABASE_URL") or settings.database_url
    if "test" not in urlparse(db_url).path.lstrip("/").lower():
        return
    asyncio.run(_truncate_test_tables(db_url))
    redis_url = os.environ.get("TEST_REDIS_URL")
    if redis_url:
        asyncio.run(_flush_test_redis(redis_url))


@pytest.fixture(scope="session", autouse=True)
def _ensure_seed_skills(_reset_volatile_state):
    """空库也能跑"读真库技能"的用例：缺数据时导入仓库内技能。

    有 7 个用例断言 ``load_enabled_skills`` 读出来的技能库非空（触发词注入、
    提示词体积回归等）。CI 里先跑 ``python scripts/seed_skills.py`` 再 pytest
    所以能过；换台机器直接 ``pytest`` 就会因"技能库为空"成片失败，答辩现场
    最容易误判成代码坏了。

    这里在会话开始时跑一次同样的导入脚本（按名称幂等 upsert，不会覆盖已有
    配置），让测试自包含；不复制脚本里的解析逻辑，避免两处口径漂移。
    """
    backend_dir = Path(__file__).resolve().parents[1]
    script = backend_dir / "scripts" / "seed_skills.py"
    if not script.exists():  # pragma: no cover - 仓库结构异常
        return
    env = os.environ.copy()
    env["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or settings.database_url
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-2000:]
        pytest.fail(
            "技能库导入失败，依赖真实技能库的用例无法成立。\n"
            f"命令：cd {backend_dir} && python scripts/seed_skills.py\n{detail}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _fresh_source_cache():
    """避免 linecache 缓存的上一个版本源码让 inspect.getsource 串行号。

    源码契约测试会按行号截取函数；Windows 的 mtime 精度较粗，连续改文件后
    linecache 可能仍命中旧内容，导致拿到同文件里的另一个函数。
    """
    import linecache

    linecache.clearcache()
    yield
    linecache.clearcache()


@pytest.fixture(autouse=True)
def _stable_team_mode(monkeypatch):
    """测试不依赖本地 backend/.env 的分工模式。

    开发环境可能为了演示把 TEAM_MODE 设成 im_group；单元测试统一从
    合同网主线开始，需要实验模式的用例在用例体内显式 monkeypatch。
    """
    monkeypatch.setattr(settings, "team_mode", "central")
    monkeypatch.setattr(settings, "team_experiment_enabled", False)


@pytest.fixture(autouse=True)
def _no_docker_in_tests(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_docker_isolation", "off")
    # 单测不访问 PyPI；需要验证依赖安装的用例自行打开并 monkeypatch
    monkeypatch.setattr(settings, "sandbox_install_deps", False)


@pytest.fixture(autouse=True)
def _stable_pro_extensions(monkeypatch):
    """测试不依赖本地 backend/.env 的 Pro 扩展开关。

    开发环境可能为了让 Pro 真实执行 AutoGen/CrewAI 而打开这些开关；
    单元测试统一从关闭状态开始，需要真实后端的用例在用例体内显式打开。
    """
    monkeypatch.setattr(settings, "pro_autogen_enabled", False)
    monkeypatch.setattr(settings, "pro_crewai_enabled", False)
    monkeypatch.setattr(settings, "pro_plan_review_enabled", False)


@pytest.fixture(autouse=True)
def _reset_submit_quota():
    """清空真实 Redis 中的提交配额，避免重复跑全量时累计到 20 次上限。"""
    try:
        import redis

        client = redis.Redis.from_url(settings.redis_url, decode_responses=True, protocol=2)
        keys = list(client.scan_iter("ratelimit:sw:submit:*")) + list(client.scan_iter("submit:*"))
        if keys:
            client.delete(*keys)
        client.close()
    except Exception:
        # Redis 不可用时业务侧已有内存兜底，测试不因清理失败中断。
        pass
    yield


async def _ensure_seed_users() -> tuple[object, object]:
    """保证库里有 admin 与 demo_user 两个演示账号，返回 (admin, normal)。

    CI 的数据库是空库（alembic + seed_skills，不含用户），本地开发库则通常
    已有账号。依赖用户的测试统一走这里，保证两边行为一致。
    """
    from sqlalchemy import select

    from app.db import async_session
    from app.models.user import User
    from app.services.auth_service import _hash_password
    async with async_session() as db:
        # 优先按用户名定位演示账号：数据库中若存在其它测试创建的用户，
        # "任意非管理员" 可能不是 demo_user，导致以 demo_user 登录的用例
        # 与夹具返回的 normal 不一致。
        admin = (
            await db.execute(select(User).where(User.username == "admin").limit(1))
        ).scalars().first()
        if admin is None:
            admin = (
                await db.execute(select(User).where(User.role == "admin").limit(1))
            ).scalars().first()
        normal = (
            await db.execute(
                select(User)
                .where(User.username == "demo_user", User.status == "active")
                .limit(1)
            )
        ).scalars().first()
        if normal is None:
            normal = (
                await db.execute(
                    select(User)
                    .where(User.role != "admin", User.status == "active")
                    .limit(1)
                )
            ).scalars().first()
        if admin is None:
            admin = User(
                username="admin",
                password_hash=await asyncio.to_thread(_hash_password, "Admin@12345"),
                nickname="系统管理员",
                role="admin",
                status="active",
            )
            db.add(admin)
        if normal is None:
            normal = User(
                username="demo_user",
                password_hash=await asyncio.to_thread(_hash_password, "Demo@12345"),
                nickname="演示用户",
                role="user",
                status="active",
            )
            db.add(normal)
        if admin in db.new or normal in db.new:
            await db.commit()
            await db.refresh(admin)
            await db.refresh(normal)
        return admin, normal


@pytest_asyncio.fixture
async def seed_users():
    """异步夹具：确保 admin/demo_user 存在并返回 (admin, normal)。"""
    return await _ensure_seed_users()


@pytest.fixture(autouse=True)
def _reset_virus_scan_breaker():
    """每个用例前复位 ClamAV 熔断器。

    熔断器是模块级状态，跨用例残留会让"前一个用例连续失败 3 次"把后面
    本该走真实分支的用例直接短路成 ScannerUnavailable。生产行为不变，
    测试必须可重复。
    """
    from app.core import virus_scan

    virus_scan.reset_breaker()
    yield
    virus_scan.reset_breaker()
