# -*- coding: utf-8 -*-
"""启动链路与服务层覆盖率补充。

约束：
- 不修改 app/ 业务代码，仅通过 monkeypatch / 假对象覆盖正常与异常分支；
- 数据库使用 TEST_DATABASE_URL 指向的独立测试库，Redis 使用 TEST_REDIS_URL；
- 所有用例使用随机标识，避免跨用例累计限流/信誉状态。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, select, update

import app.main as main_mod
from app.config import settings
from app.db import async_session
from app.models.agent import Agent
from app.models.config import SystemConfig
from app.models.device_trust import DeviceTrust
from app.models.intent import Intent
from app.models.message import Message
from app.models.pro import IdempotencyRecord, OutboxEvent, ProCheckpoint
from app.models.project import Project
from app.models.recovery_code import RecoveryCode
from app.models.refresh_token import RefreshToken
from app.models.task import SubTask, Task
from app.models.upload_session import UploadSession
from app.models.user import User
from app.services import auth_service

_PASSWORD_CACHE: dict[str, str] = {}


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


async def _hash(password: str) -> str:
    if password not in _PASSWORD_CACHE:
        _PASSWORD_CACHE[password] = await asyncio.to_thread(
            auth_service._hash_password, password
        )
    return _PASSWORD_CACHE[password]


@pytest_asyncio.fixture
async def db():
    async with async_session() as session:
        yield session


@pytest_asyncio.fixture(autouse=True)
async def _fresh_redis_pool():
    """Redis 连接池不能跨事件循环复用，否则会出现 "Event loop is closed"。"""
    import app.core.redis_client as rc

    rc._pool = None
    rc._pubsub_pool = None
    rc._pubsub = None
    yield
    rc._pool = None
    rc._pubsub_pool = None
    rc._pubsub = None


async def _make_user(
    db,
    *,
    role: str = "user",
    status: str = "active",
    password: str = "Pass@12345",
    password_hash=...,
    mfa_enabled: bool = False,
    mfa_secret: str | None = None,
) -> User:
    user = User(
        username=_uniq("covuser"),
        password_hash=(await _hash(password)) if password_hash is ... else password_hash,
        nickname="cov",
        email="",
        role=role,
        status=status,
        mfa_enabled=mfa_enabled,
        mfa_secret=mfa_secret,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _purge_user(db, user_id: str) -> None:
    await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    await db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
    await db.execute(delete(Agent).where(Agent.owner_id == user_id))
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


async def _purge_intent(db, intent_id: str) -> None:
    await db.execute(delete(SubTask).where(SubTask.task_id.in_(
        select(Task.id).where(Task.intent_id == intent_id)
    )))
    await db.execute(delete(Task).where(Task.intent_id == intent_id))
    await db.execute(delete(Intent).where(Intent.id == intent_id))
    await db.commit()


# ══════════════════════════════════════════════════════════════════════
# app/config.py
# ══════════════════════════════════════════════════════════════════════


def test_is_production_variants(monkeypatch):
    import app.config as config_mod

    for value, expected in (
        ("production", True),
        ("prod", True),
        ("PRODUCTION", True),
        ("development", False),
        ("", False),
    ):
        monkeypatch.setattr(settings, "environment", value)
        assert config_mod.is_production() is expected


def test_apply_production_defaults(monkeypatch):
    import app.config as config_mod

    fake = SimpleNamespace(allow_registration=True, model_fields_set=set())
    monkeypatch.setattr(config_mod, "settings", fake)
    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    monkeypatch.delenv("ALLOW_REGISTRATION", raising=False)
    config_mod._apply_production_defaults()
    assert fake.allow_registration is False

    fake.allow_registration = True
    fake.model_fields_set = {"allow_registration"}
    config_mod._apply_production_defaults()
    assert fake.allow_registration is True

    fake.allow_registration = True
    fake.model_fields_set = set()
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    config_mod._apply_production_defaults()
    assert fake.allow_registration is True

    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake.allow_registration = True
    config_mod._apply_production_defaults()
    assert fake.allow_registration is True


def test_ensure_bootstrap_admin_token(monkeypatch):
    import app.config as config_mod

    fake = SimpleNamespace(bootstrap_admin_token="")
    monkeypatch.setattr(config_mod, "settings", fake)
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    config_mod._ensure_bootstrap_admin_token()

    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    fake.bootstrap_admin_token = "  tok  "
    config_mod._ensure_bootstrap_admin_token()

    fake.bootstrap_admin_token = ""
    with pytest.raises(RuntimeError):
        config_mod._ensure_bootstrap_admin_token()


def test_ensure_sandbox_isolation(monkeypatch):
    """生产环境必须显式声明容器隔离 + 严格限制，否则拒绝启动。

    演示机的 .env 是 development，这条守卫不该影响它；一旦 ENVIRONMENT
    改成 production，把演示配置原样带过去就会在这里 fail-fast，而不是
    静默让生成代码跑在宿主机上。
    """
    import app.config as config_mod

    fake = SimpleNamespace(
        sandbox_enabled=True,
        sandbox_docker_isolation="on",
        sandbox_require_limits=True,
    )
    monkeypatch.setattr(config_mod, "settings", fake)

    # 非生产：一律放行（演示机 auto/off 也不拦）
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake.sandbox_docker_isolation = "auto"
    fake.sandbox_require_limits = False
    config_mod._ensure_sandbox_isolation()

    # 生产 + 完全合规：放行
    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    fake.sandbox_docker_isolation = "on"
    fake.sandbox_require_limits = True
    config_mod._ensure_sandbox_isolation()

    # 生产但没在执行生成代码（显式关闭沙箱）：放行
    fake.sandbox_enabled = False
    fake.sandbox_docker_isolation = "auto"
    config_mod._ensure_sandbox_isolation()

    # 生产 + auto / off / 空：一律拒绝
    fake.sandbox_enabled = True
    for mode in ("auto", "off", "", " AUTO "):
        fake.sandbox_docker_isolation = mode
        fake.sandbox_require_limits = True
        with pytest.raises(RuntimeError):
            config_mod._ensure_sandbox_isolation()

    # 生产 + isolation=on 但没开严格限制：同样拒绝（降级跑也算没隔离）
    fake.sandbox_docker_isolation = "on"
    fake.sandbox_require_limits = False
    with pytest.raises(RuntimeError):
        config_mod._ensure_sandbox_isolation()

    # 接线检查：守卫必须在模块导入时被调用，否则等于只写了个函数
    import inspect
    import re

    source = inspect.getsource(config_mod)
    assert re.search(r"^_ensure_sandbox_isolation\(\)$", source, re.MULTILINE)


def test_ensure_jwt_secret_branches(monkeypatch, tmp_path):
    import app.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "settings",
        SimpleNamespace(jwt_secret_key="explicit-secret"),
    )
    config_mod._ensure_jwt_secret()  # 已配置：直接返回

    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    monkeypatch.setattr(
        config_mod, "settings", SimpleNamespace(jwt_secret_key=config_mod.DEFAULT_JWT_SECRET)
    )
    with pytest.raises(RuntimeError):
        config_mod._ensure_jwt_secret()

    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake_file = tmp_path / "app" / "config.py"
    fake_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "__file__", str(fake_file))

    # 不存在 → 生成并持久化
    fake = SimpleNamespace(jwt_secret_key=config_mod.DEFAULT_JWT_SECRET)
    monkeypatch.setattr(config_mod, "settings", fake)
    config_mod._ensure_jwt_secret()
    secret_path = tmp_path / ".jwt_secret"
    assert secret_path.exists()
    generated = secret_path.read_text(encoding="utf-8").strip()
    assert fake.jwt_secret_key == generated

    # 已存在 → 读取复用
    fake.jwt_secret_key = config_mod.DEFAULT_JWT_SECRET
    config_mod._ensure_jwt_secret()
    assert fake.jwt_secret_key == generated


def test_ensure_jwt_secret_os_error_and_exists(monkeypatch, tmp_path):
    import app.config as config_mod

    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake_file = tmp_path / "app" / "config.py"
    fake_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "__file__", str(fake_file))
    fake = SimpleNamespace(jwt_secret_key=config_mod.DEFAULT_JWT_SECRET)
    monkeypatch.setattr(config_mod, "settings", fake)

    def _oserror(*args, **kwargs):
        raise OSError("no permission")

    monkeypatch.setattr(config_mod.os, "open", _oserror)
    config_mod._ensure_jwt_secret()
    assert fake.jwt_secret_key != config_mod.DEFAULT_JWT_SECRET
    monkeypatch.undo()

    # 文件被并发创建（FileExistsError）→ 循环后兜底随机密钥
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    monkeypatch.setattr(config_mod, "__file__", str(fake_file))
    fake2 = SimpleNamespace(jwt_secret_key=config_mod.DEFAULT_JWT_SECRET)
    monkeypatch.setattr(config_mod, "settings", fake2)

    def _exists(*args, **kwargs):
        raise FileExistsError()

    monkeypatch.setattr(config_mod.os, "open", _exists)
    config_mod._ensure_jwt_secret()
    assert fake2.jwt_secret_key != config_mod.DEFAULT_JWT_SECRET


def test_ensure_encryption_key_branches(monkeypatch, tmp_path):
    import app.config as config_mod

    monkeypatch.setattr(config_mod, "settings", SimpleNamespace(encryption_key="abs"))
    config_mod._ensure_encryption_key()

    fake = SimpleNamespace(encryption_key="")
    monkeypatch.setattr(config_mod, "settings", fake)
    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    with pytest.raises(RuntimeError):
        config_mod._ensure_encryption_key()

    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake_file = tmp_path / "app" / "config.py"
    fake_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "__file__", str(fake_file))
    config_mod._ensure_encryption_key()
    key_path = tmp_path / ".encryption_key"
    assert key_path.exists()
    generated = key_path.read_text(encoding="utf-8").strip()
    assert fake.encryption_key == generated

    # 已存在 → 读取
    fake.encryption_key = ""
    config_mod._ensure_encryption_key()
    assert fake.encryption_key == generated


def test_ensure_encryption_key_os_error(monkeypatch, tmp_path):
    import app.config as config_mod

    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    fake_file = tmp_path / "app" / "config.py"
    fake_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "__file__", str(fake_file))
    fake = SimpleNamespace(encryption_key="")
    monkeypatch.setattr(config_mod, "settings", fake)

    def _oserror(*args, **kwargs):
        raise OSError("ro")

    monkeypatch.setattr(config_mod.os, "open", _oserror)
    config_mod._ensure_encryption_key()
    assert fake.encryption_key


def test_ensure_cookie_security(monkeypatch):
    import app.config as config_mod

    monkeypatch.setattr(config_mod, "settings", SimpleNamespace(cookie_secure=False))
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    config_mod._ensure_cookie_security()

    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    with pytest.raises(RuntimeError):
        config_mod._ensure_cookie_security()

    monkeypatch.setattr(config_mod, "settings", SimpleNamespace(cookie_secure=True))
    config_mod._ensure_cookie_security()


def test_ensure_event_signing_key(monkeypatch):
    import app.config as config_mod

    fake = SimpleNamespace(event_signing_key="", agent_task_token="")
    monkeypatch.setattr(config_mod, "settings", fake)
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    config_mod._ensure_event_signing_key()

    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    fake.event_signing_key = "k"
    config_mod._ensure_event_signing_key()

    fake.event_signing_key = ""
    fake.agent_task_token = "t"
    config_mod._ensure_event_signing_key()

    fake.agent_task_token = ""
    with pytest.raises(RuntimeError):
        config_mod._ensure_event_signing_key()


def test_warn_loopback_only_cors(monkeypatch):
    import app.config as config_mod

    warnings: list[str] = []
    monkeypatch.setattr(config_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))

    fake = SimpleNamespace(cors_origins="http://localhost:5173", frontend_base_url="")
    monkeypatch.setattr(config_mod, "settings", fake)
    monkeypatch.setattr(config_mod, "is_production", lambda: False)
    config_mod._warn_loopback_only_cors()
    assert not warnings

    monkeypatch.setattr(config_mod, "is_production", lambda: True)
    config_mod._warn_loopback_only_cors()
    assert warnings

    warnings.clear()
    fake.cors_origins = "https://app.example.com"
    fake.frontend_base_url = "https://ops.example.com"
    config_mod._warn_loopback_only_cors()
    assert not warnings


def test_get_worker_count(monkeypatch):
    from app.config import get_worker_count

    for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        monkeypatch.delenv(key, raising=False)
    assert get_worker_count() == 1

    monkeypatch.setenv("WEB_CONCURRENCY", "not-a-number")
    monkeypatch.setenv("UVICORN_WORKERS", "3")
    assert get_worker_count() == 3

    monkeypatch.setenv("WEB_CONCURRENCY", "0")
    assert get_worker_count() == 1


# ══════════════════════════════════════════════════════════════════════
# app/services/storage.py
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def local_store(tmp_path):
    from app.services.storage import LocalStorage

    return LocalStorage(tmp_path / "archive")


def test_local_storage_full_cycle(local_store, tmp_path):
    from app.services.storage import StorageError

    obj = local_store.put_bytes("p/a.txt", b"hello")
    assert obj.backend == "local" and obj.size == 5
    assert obj.url is None
    assert local_store.exists("p/a.txt")
    assert not local_store.exists("p/missing.txt")
    with pytest.raises(StorageError):
        local_store.put_bytes("../escape.txt", b"x")
    assert local_store.exists("../escape.txt") is False

    src = tmp_path / "src.bin"
    src.write_bytes(b"123456")
    obj2 = local_store.put_file("p/src.bin", src)
    assert obj2.size == 6

    health = local_store.health()
    assert health["writable"] is True

    deleted = local_store.delete("p/a.txt", retention_days=1)
    assert deleted["trash_key"] == "trash/p/a.txt"
    assert local_store.list_trash()
    restored = local_store.restore("p/a.txt")
    assert restored["restored"] is True
    local_store.delete("p/a.txt")

    with pytest.raises(StorageError):
        local_store.delete("p/nope.txt")
    with pytest.raises(StorageError):
        local_store.restore("p/nope.txt")

    # 损坏的 manifest 被跳过
    bad = local_store._path("trash/p/broken.manifest.json")
    bad.write_text("{not-json", encoding="utf-8")
    assert isinstance(local_store.list_trash(), list)

    # 到期对象被物理删除
    local_store.purge_expired()
    local_store.delete("p/old.txt") if local_store.exists("p/old.txt") else None


def test_local_storage_purge_expired(local_store, monkeypatch):
    local_store.put_bytes("p/gone.txt", b"x")
    local_store.delete("p/gone.txt", retention_days=0)
    # 把 purge_at 改到过去
    manifest = local_store._trash_manifest("p/gone.txt")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["purge_at"] = time.time() - 10
    manifest.write_text(json.dumps(data), encoding="utf-8")
    result = local_store.purge_expired()
    assert "p/gone.txt" in result["purged"]


def test_local_storage_health_readonly(local_store, monkeypatch):
    def boom(self, data, encoding="utf-8"):
        raise PermissionError("ro")

    monkeypatch.setattr(Path, "write_text", boom)
    health = local_store.health()
    assert health["writable"] is False and "PermissionError" in health["detail"]


def _install_fake_oss2(
    monkeypatch,
    *,
    fail_sign=False,
    fail_exists=False,
    fail_health=False,
    fail_lifecycle=False,
    objects=None,
):
    calls: dict = {}
    mod = types.ModuleType("oss2")

    class Auth:
        def __init__(self, ak, sk):
            calls["auth"] = (ak, sk)

    class Bucket:
        def __init__(self, auth, endpoint, name):
            calls["bucket"] = (endpoint, name)

        def put_object(self, key, data):
            calls.setdefault("puts", []).append((key, len(data)))

        def put_object_from_file(self, key, path):
            calls.setdefault("puts", []).append((key, Path(path).stat().st_size))

        def sign_url(self, method, key, expires, slash_safe=True):
            if fail_sign:
                raise RuntimeError("sign failed")
            return f"https://{key}?sig=fake"

        def object_exists(self, key):
            if fail_exists:
                raise RuntimeError("exists failed")
            return key.endswith("exists")

        def get_bucket_info(self):
            if fail_health:
                raise RuntimeError("health failed")
            return SimpleNamespace(location="oss-cn")

        def copy_object(self, bucket, src, dst):
            calls.setdefault("copies", []).append((src, dst))

        def delete_object(self, key):
            calls.setdefault("deletes", []).append(key)

        def list_objects(self, prefix):
            return SimpleNamespace(object_list=list(objects or []))

        def put_bucket_lifecycle(self, rules):
            if fail_lifecycle:
                raise RuntimeError("lifecycle failed")
            calls["lifecycle"] = rules

    mod.Auth = Auth
    mod.Bucket = Bucket
    mod.models = SimpleNamespace(LifecycleRule=lambda *a, **k: ("rule", a, k))
    monkeypatch.setitem(sys.modules, "oss2", mod)
    return calls


def test_oss_requires_config():
    from app.services.storage import OssStorage, StorageError

    with pytest.raises(StorageError):
        OssStorage("", "", "", "")


def test_oss_missing_sdk(monkeypatch):
    from app.services.storage import OssStorage, StorageError

    store = OssStorage("https://oss", "b", "ak", "sk")
    monkeypatch.setitem(sys.modules, "oss2", None)
    with pytest.raises(StorageError):
        store._bucket()


def test_oss_storage_main_paths(monkeypatch, tmp_path):
    from app.services.storage import OssStorage

    calls = _install_fake_oss2(monkeypatch)
    store = OssStorage("https://oss-cn.aliyuncs.com", "bkt", "ak", "sk", prefix="iacp")
    src = tmp_path / "x.bin"
    src.write_bytes(b"abc")

    obj = store.put_bytes("p/x.bin", b"abcd")
    assert obj.key == "iacp/p/x.bin" and obj.size == 4
    obj2 = store.put_file("p/y.bin", src)
    assert obj2.size == 3
    assert store.url_for("p/x.bin").startswith("https://iacp/p/x.bin")
    assert store.exists("p/x.bin") is False
    assert store.health()["region"] == "oss-cn"

    deleted = store.delete("p/x.bin", retention_days=1)
    assert deleted["trash_key"] == "iacp/trash/p/x.bin"
    restored = store.restore("p/x.bin")
    assert restored["restored"] is True
    assert calls.get("copies")

    rule = store.setup_lifecycle_rule(3)
    assert rule["ok"] is True
    assert calls.get("lifecycle")


def test_oss_error_branches(monkeypatch):
    from app.services.storage import OssStorage

    _install_fake_oss2(
        monkeypatch, fail_sign=True, fail_exists=True, fail_health=True
    )
    store = OssStorage("https://oss", "b", "ak", "sk")
    assert store.url_for("k") is None
    assert store.exists("k") is False
    health = store.health()
    assert health["ok"] is False and "health failed" in health["detail"]


def test_oss_lifecycle_failure(monkeypatch):
    from app.services.storage import OssStorage

    _install_fake_oss2(monkeypatch, fail_lifecycle=True)
    store = OssStorage("https://oss", "b", "ak", "sk")
    result = store.setup_lifecycle_rule(5)
    assert result["ok"] is False


def test_oss_trash_listing_and_purge(monkeypatch):
    from app.services.storage import OssStorage

    objects = [
        SimpleNamespace(key="iacp/trash/a.bin", size=10),
        SimpleNamespace(key="iacp/trash/b.manifest.json", size=1),
    ]
    calls = _install_fake_oss2(monkeypatch, objects=objects)
    store = OssStorage("https://oss", "b", "ak", "sk", prefix="iacp")
    items = store.list_trash()
    assert [i["key"] for i in items] == ["a.bin"]

    monkeypatch.setattr(
        store,
        "list_trash",
        lambda: [{"key": "old", "trash_key": "iacp/trash/old", "purge_at": 1}],
    )
    result = store.purge_expired()
    assert result["purged"] == ["old"]
    assert "iacp/trash/old" in calls.get("deletes", [])


def test_build_storage_variants(monkeypatch, tmp_path):
    from app.services import storage as storage_mod

    monkeypatch.setattr(settings, "storage_backend", "local")
    monkeypatch.setattr(settings, "storage_local_root", str(tmp_path / "root"))
    store = storage_mod.build_storage()
    assert store.backend == "local"

    monkeypatch.setattr(settings, "storage_backend", "fake")
    monkeypatch.setattr(settings, "oss_bucket", "fake-b")
    monkeypatch.setattr(settings, "oss_prefix", "pre")
    fake = storage_mod.build_storage()
    assert fake.backend == "fake-oss"

    monkeypatch.setattr(settings, "storage_backend", "oss")
    monkeypatch.setattr(settings, "oss_endpoint", "https://oss")
    monkeypatch.setattr(settings, "oss_bucket", "b")
    monkeypatch.setattr(settings, "oss_access_key_id", "ak")
    monkeypatch.setattr(settings, "oss_access_key_secret", "sk")
    assert storage_mod.build_storage().backend == "oss"

    monkeypatch.setattr(settings, "storage_backend", "s3")
    with pytest.raises(storage_mod.StorageError):
        storage_mod.build_storage()


def test_get_storage_cache_and_health(monkeypatch):
    from app.services import storage as storage_mod

    sentinel = SimpleNamespace(health=lambda: {"ok": True})
    monkeypatch.setattr(storage_mod, "build_storage", lambda: sentinel)
    storage_mod.reset_storage()
    assert storage_mod.get_storage() is sentinel
    assert storage_mod.get_storage() is sentinel
    assert storage_mod.storage_health() == {"ok": True}
    storage_mod.reset_storage()

    monkeypatch.setattr(
        storage_mod,
        "get_storage",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    health = storage_mod.storage_health()
    assert health["ok"] is False and "boom" in health["detail"]


def test_archive_directory_errors_and_name(tmp_path):
    from app.services.storage import LocalStorage, StorageError, archive_directory

    with pytest.raises(StorageError):
        archive_directory(tmp_path / "missing", "projects")

    src = tmp_path / "proj"
    src.mkdir()
    (src / "main.py").write_text("print(1)", encoding="utf-8")
    store = LocalStorage(tmp_path / "archive")
    obj = archive_directory(src, "projects", storage=store, name="custom.tar.gz")
    assert obj.key == "projects/custom.tar.gz"


# ══════════════════════════════════════════════════════════════════════
# app/services/device_risk.py
# ══════════════════════════════════════════════════════════════════════


def test_device_risk_helpers(monkeypatch):
    from app.services import device_risk

    assert device_risk.hash_device("") == device_risk.hash_device("unknown")
    assert device_risk._score_from_trust(-50) == 50.0
    assert device_risk._score_from_trust(500) == 0.0
    assert device_risk.decide_challenge({"level": "high"}, True) == "mfa"
    assert device_risk.decide_challenge({"level": "high"}, False) == "captcha"
    assert device_risk.decide_challenge({"level": "medium"}, False) == "captcha"
    assert device_risk.decide_challenge({}, False) == "none"


@pytest.mark.asyncio
async def test_device_risk_backend_unavailable(db, monkeypatch):
    from app.core.redis_client import RateLimitBackendUnavailable
    from app.services import device_risk

    async def _raise(key, window):
        raise RateLimitBackendUnavailable()

    monkeypatch.setattr(device_risk, "rate_limit_count", _raise)
    risk = await device_risk.assess(db, client_id="ip", device_id="dev")
    assert risk["level"] == "high"


@pytest.mark.asyncio
async def test_device_risk_assess_and_trust(db, monkeypatch):
    from app.services import device_risk

    device = _uniq("dev")
    risk = await device_risk.assess(db, client_id="", device_id="")
    assert risk["level"] in ("low", "medium", "high")

    # 未知设备不建行
    assert await device_risk._lookup_trust(db, device_risk.hash_device(device)) is None
    await device_risk.record_success(db, device, "ip")
    assert await device_risk._lookup_trust(db, device_risk.hash_device(device)) is None

    # 失败落一行并拉低信誉
    for _ in range(3):
        await device_risk.record_failure(db, device, "ip")
    row = await device_risk._lookup_trust(db, device_risk.hash_device(device))
    assert row is not None and row.trust_score < 100

    risk2 = await device_risk.assess(db, client_id="", device_id=device)
    assert risk2["score"] > 0

    # 成功登录提升已有记录
    await device_risk.record_success(db, device, "ip")
    await db.refresh(row)
    assert row.success_count >= 1

    # device_id 为空 / db 为 None：直接返回
    await device_risk.record_success(db, "", "ip")
    await device_risk.record_failure(db, "", "ip")
    await device_risk.record_success(None, device, "ip")
    await device_risk.record_failure(None, device, "ip")


@pytest.mark.asyncio
async def test_device_risk_trust_conflict(db, monkeypatch):
    from app.services import device_risk

    device = _uniq("dev")
    hashed = device_risk.hash_device(device)
    existing = DeviceTrust(device_hash=hashed, trust_score=42.0)
    db.add(existing)
    await db.commit()

    async def boom(*args, **kwargs):
        raise RuntimeError("flush conflict")

    monkeypatch.setattr(db, "flush", boom)
    row = await device_risk._trust(db, hashed)
    assert row is not None and row.trust_score == 42.0


@pytest.mark.asyncio
async def test_device_risk_record_exceptions(db, monkeypatch):
    from app.services import device_risk

    device = _uniq("dev")

    async def commit_boom():
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", commit_boom)
    await device_risk.record_success(db, device, "ip")  # 无行 → 提前返回
    await device_risk.record_failure(db, device, "ip")  # 提交失败被吞掉


# ══════════════════════════════════════════════════════════════════════
# app/services/storage_quota.py
# ══════════════════════════════════════════════════════════════════════


def test_quota_limit(monkeypatch):
    from app.services import storage_quota

    monkeypatch.setattr(settings, "user_storage_quota_bytes", 0)
    assert storage_quota.quota_limit() == 0
    monkeypatch.setattr(settings, "user_storage_quota_bytes", -5)
    assert storage_quota.quota_limit() == 0
    monkeypatch.setattr(settings, "user_storage_quota_bytes", 10 * 1024**3)
    assert storage_quota.quota_limit() == 2**31 - 1
    monkeypatch.setattr(settings, "user_storage_quota_bytes", 1024)
    assert storage_quota.quota_limit() == 1024


@pytest.mark.asyncio
async def test_quota_used_and_assert(db, monkeypatch):
    from app.services import storage_quota

    owner = _uniq("own")
    monkeypatch.setattr(settings, "upload_chunk_max_bytes", 10)
    project = Project(name="p", owner_id=owner, files=[], file_count=0, total_size=100)
    session = UploadSession(
        owner_id=owner, filename="f", total_size=50, status="uploading"
    )
    db.add_all([project, session])
    await db.commit()
    try:
        used = await storage_quota.used_bytes(db, owner)
        assert used == 160

        monkeypatch.setattr(settings, "user_storage_quota_bytes", 0)
        await storage_quota.assert_within_quota(db, owner, 10)
        monkeypatch.setattr(settings, "user_storage_quota_bytes", 1000)
        await storage_quota.assert_within_quota(db, "", 10)
        await storage_quota.assert_within_quota(db, owner, 1)

        with pytest.raises(storage_quota.StorageQuotaExceeded) as exc:
            await storage_quota.assert_within_quota(db, owner, 10000)
        assert exc.value.used == 160
    finally:
        await db.execute(delete(UploadSession).where(UploadSession.owner_id == owner))
        await db.execute(delete(Project).where(Project.owner_id == owner))
        await db.commit()


# ══════════════════════════════════════════════════════════════════════
# app/services/pro_retention.py
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_purge_pro_data(db, monkeypatch):
    from app.services import pro_retention

    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    idem = IdempotencyRecord(
        idempotency_key=_uniq("idem"),
        request_hash="h",
        status="completed",
        expires_at=old,
    )
    outbox = OutboxEvent(
        event_id=_uniq("evt"),
        event_type="t",
        aggregate_type="task",
        aggregate_id="a",
        partition_key="k",
        payload={},
        status="published",
    )
    checkpoint = ProCheckpoint(
        execution_id=_uniq("exec"), task_id="t", graph_state={}
    )
    db.add_all([idem, outbox, checkpoint])
    await db.commit()
    # 让 outbox/checkpoint 的时间足够老
    await db.execute(
        update(OutboxEvent).where(OutboxEvent.id == outbox.id).values(created_at=old)
    )
    await db.execute(
        update(ProCheckpoint).where(ProCheckpoint.id == checkpoint.id).values(updated_at=old)
    )
    await db.commit()

    dry = await pro_retention.purge_pro_data(dry_run=True)
    assert dry["dry_run"] is True
    assert dry["idempotency_deleted"] >= 1
    assert dry["outbox_deleted"] >= 1
    assert dry["checkpoints_deleted"] >= 1

    real = await pro_retention.purge_pro_data()
    assert real["idempotency_deleted"] >= 1
    assert real["outbox_deleted"] >= 1
    assert real["checkpoints_deleted"] >= 1

    # 全部保留期为 0 → 跳过
    monkeypatch.setattr(settings, "pro_idempotency_retention_days", 0)
    monkeypatch.setattr(settings, "pro_outbox_retention_days", 0)
    monkeypatch.setattr(settings, "pro_checkpoint_retention_days", 0)
    skipped = await pro_retention.purge_pro_data()
    assert skipped["idempotency_deleted"] == 0


@pytest.mark.asyncio
async def test_run_pro_retention(monkeypatch):
    import app.core.redis_client as rc
    from app.services import pro_retention

    monkeypatch.setattr(settings, "pro_retention_enabled", False)
    assert await pro_retention.run_pro_retention() == {}

    monkeypatch.setattr(settings, "pro_retention_enabled", True)

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(rc, "acquire_lock", _none)
    assert await pro_retention.run_pro_retention() == {}

    async def _tok(*a, **k):
        return "tok"

    released = {"n": 0}

    async def _release(*a, **k):
        released["n"] += 1
        return True

    async def _stats(*a, **k):
        return {
            "idempotency_deleted": 1,
            "outbox_deleted": 2,
            "checkpoints_deleted": 3,
        }

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)
    monkeypatch.setattr(pro_retention, "purge_pro_data", _stats)
    stats = await pro_retention.run_pro_retention()
    assert stats["outbox_deleted"] == 2
    assert released["n"] == 1


# ══════════════════════════════════════════════════════════════════════
# app/services/skill_service.py
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_skill_crud(db):
    from app.schemas.skill import SkillConfigCreate, SkillConfigUpdate
    from app.services import skill_service

    name = _uniq("skill")
    created = await skill_service.create_skill(
        db,
        SkillConfigCreate(
            name=name, display_name="显示", description="d", config={"a": 1}
        ),
    )
    try:
        skills = await skill_service.list_skills(db)
        assert any(s.id == created.id for s in skills)
        assert (await skill_service.get_skill(db, created.id)).id == created.id
        assert await skill_service.get_skill(db, "missing") is None

        updated = await skill_service.update_skill(
            db, created.id, SkillConfigUpdate(display_name="新", enabled=False)
        )
        assert updated.display_name == "新"
        assert await skill_service.update_skill(db, "missing", SkillConfigUpdate()) is None

        toggled = await skill_service.toggle_skill(db, created.id)
        assert toggled.enabled is True
        assert await skill_service.toggle_skill(db, "missing") is None
    finally:
        if await skill_service.get_skill(db, created.id):
            assert await skill_service.delete_skill(db, created.id) is True
        assert await skill_service.delete_skill(db, created.id) is False


# ══════════════════════════════════════════════════════════════════════
# app/services/user_service.py
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_user_service_queries(db):
    from app.services import user_service

    page = await user_service.list_users(db, page=1, page_size=5)
    assert page["page"] == 1 and "items" in page

    user = await _make_user(db)
    try:
        # q 同时匹配用户名/昵称/邮箱，且不影响原有分页
        matched = await user_service.list_users(db, page=1, page_size=5, q=user.username)
        assert any(item["id"] == user.id for item in matched["items"])
        empty = await user_service.list_users(db, page=1, page_size=5, q="no-such-user-xyz")
        assert empty["items"] == []
        detail = await user_service.get_user(db, user.id)
        assert detail["id"] == user.id
        with pytest.raises(HTTPException) as exc:
            await user_service.get_user(db, "missing")
        assert exc.value.status_code == 404
    finally:
        await _purge_user(db, user.id)


@pytest.mark.asyncio
async def test_update_notification_email(db):
    from app.services import user_service

    user = await _make_user(db)
    try:
        with pytest.raises(HTTPException) as exc:
            await user_service.update_notification_email(db, user.id, "bad")
        assert exc.value.status_code == 400

        with pytest.raises(HTTPException):
            await user_service.update_notification_email(db, "missing", "")

        result = await user_service.update_notification_email(db, user.id, "a@b.com")
        assert result["email"] == "a@b.com"
    finally:
        await _purge_user(db, user.id)


@pytest.mark.asyncio
async def test_update_user_status_and_role(db, seed_users):
    from app.services import user_service

    admin, _normal = seed_users
    user = await _make_user(db)
    ops = await _make_user(db, role="ops_admin")
    try:
        with pytest.raises(HTTPException) as exc:
            await user_service.update_user_status(db, "missing", "disabled")
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc2:
            await user_service.update_user_status(db, admin.id, "disabled")
        assert exc2.value.status_code == 400

        with pytest.raises(HTTPException) as exc3:
            await user_service.update_user_status(
                db, ops.id, "disabled", actor_role="biz_admin"
            )
        assert exc3.value.status_code == 403

        token = RefreshToken(
            user_id=user.id,
            token=_uniq("rt"),
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1),
        )
        db.add(token)
        await db.commit()

        disabled = await user_service.update_user_status(db, user.id, "disabled")
        assert disabled["status"] == "disabled"
        await db.refresh(token)
        assert token.revoked is True

        enabled = await user_service.update_user_status(db, user.id, "active")
        assert enabled["status"] == "active"

        with pytest.raises(HTTPException) as exc4:
            await user_service.update_user_role(db, user.id, "superuser")
        assert exc4.value.status_code == 400

        with pytest.raises(HTTPException):
            await user_service.update_user_role(db, "missing", "user")

        with pytest.raises(HTTPException) as exc5:
            await user_service.update_user_role(db, admin.id, "user")
        assert exc5.value.status_code == 400

        updated = await user_service.update_user_role(db, user.id, "biz_admin")
        assert updated["role"] == "biz_admin"
    finally:
        await _purge_user(db, user.id)
        await _purge_user(db, ops.id)


# ══════════════════════════════════════════════════════════════════════
# app/services/maintenance.py
# ══════════════════════════════════════════════════════════════════════


def _message(session_id: str, ts: datetime | None = None) -> Message:
    return Message(
        msg_id=_uniq("msg"),
        session_id=session_id,
        sender_id="s",
        receiver_id="r",
        performative="INFORM",
        content={},
        timestamp=ts or datetime.now(timezone.utc).replace(tzinfo=None),
    )


@pytest.mark.asyncio
async def test_message_stats(db):
    from app.services import maintenance

    session_id = _uniq("sess")
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90)
    db.add_all([_message(session_id), _message(session_id), _message(session_id, old)])
    await db.commit()
    try:
        stats = await maintenance.message_stats(
            session_factory=async_session, retention_days=30, max_per_session=1
        )
        assert stats["total"] >= 3
        assert stats["eligible_by_age"] >= 1
        assert stats["eligible_by_cap"] >= 1

        skipped = await maintenance.message_stats(
            session_factory=async_session, retention_days=0, max_per_session=0
        )
        assert skipped["eligible_by_age"] == 0
        assert skipped["eligible_by_cap"] == 0
    finally:
        await db.execute(delete(Message).where(Message.session_id == session_id))
        await db.commit()


@pytest.mark.asyncio
async def test_purge_messages(db):
    from app.services import maintenance

    session_id = _uniq("sess")
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90)
    db.add_all([_message(session_id, old), _message(session_id), _message(session_id)])
    await db.commit()
    try:
        dry = await maintenance.purge_messages(
            session_factory=async_session,
            retention_days=30,
            max_per_session=0,
            dry_run=True,
        )
        assert dry["deleted_by_age"] >= 1

        real = await maintenance.purge_messages(
            session_factory=async_session,
            retention_days=30,
            max_per_session=0,
        )
        assert real["deleted_by_age"] >= 1
    finally:
        await db.execute(delete(Message).where(Message.session_id == session_id))
        await db.commit()

    cap_session = _uniq("sess")
    db.add_all([_message(cap_session) for _ in range(3)])
    await db.commit()
    try:
        cap_dry = await maintenance.purge_messages(
            session_factory=async_session,
            retention_days=0,
            max_per_session=1,
            max_sessions=5,
            dry_run=True,
        )
        assert cap_dry["deleted_by_cap"] >= 2
        cap = await maintenance.purge_messages(
            session_factory=async_session,
            retention_days=0,
            max_per_session=1,
            max_sessions=5,
        )
        assert cap["deleted_by_cap"] >= 2
        assert cap["sessions_trimmed"] >= 1
    finally:
        await db.execute(delete(Message).where(Message.session_id == cap_session))
        await db.commit()


@pytest.mark.asyncio
async def test_purge_refresh_tokens(db, seed_users):
    from app.services import maintenance

    admin, _normal = seed_users
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expired = RefreshToken(
        user_id=admin.id, token=_uniq("rt"), expires_at=now - timedelta(days=1)
    )
    stale = RefreshToken(
        user_id=admin.id,
        token=_uniq("rt"),
        expires_at=now + timedelta(days=5),
        revoked=True,
    )
    fresh = RefreshToken(
        user_id=admin.id, token=_uniq("rt"), expires_at=now + timedelta(days=5)
    )
    db.add_all([expired, stale, fresh])
    await db.commit()
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.id == stale.id)
        .values(created_at=now - timedelta(days=40))
    )
    await db.commit()
    try:
        dry = await maintenance.purge_refresh_tokens(
            session_factory=async_session, retention_days=30, dry_run=True
        )
        assert dry["expired"] >= 1 and dry["stale_revoked"] >= 1

        stats = await maintenance.purge_refresh_tokens(
            session_factory=async_session, retention_days=30
        )
        assert stats["expired"] >= 1 and stats["stale_revoked"] >= 1

        none = await maintenance.purge_refresh_tokens(
            session_factory=async_session, retention_days=0
        )
        assert none["stale_revoked"] == 0
    finally:
        await db.execute(
            delete(RefreshToken).where(
                RefreshToken.id.in_([expired.id, stale.id, fresh.id])
            )
        )
        await db.commit()


@pytest.mark.asyncio
async def test_run_message_cleanup_branches(monkeypatch):
    import app.core.redis_client as rc
    from app.services import maintenance

    monkeypatch.setattr(settings, "message_cleanup_enabled", False)
    assert await maintenance.run_message_cleanup() == {}

    monkeypatch.setattr(settings, "message_cleanup_enabled", True)

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(rc, "acquire_lock", _none)
    assert await maintenance.run_message_cleanup() == {}

    async def _tok(*a, **k):
        return "t"

    async def _release(*a, **k):
        return True

    async def _purge(*a, **k):
        return {
            "scanned": 1,
            "deleted_by_age": 1,
            "deleted_by_cap": 2,
            "sessions_trimmed": 1,
            "cutoff": "x",
        }

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)
    monkeypatch.setattr(maintenance, "purge_messages", _purge)
    stats = await maintenance.run_message_cleanup()
    assert stats["deleted_by_age"] == 1


@pytest.mark.asyncio
async def test_purge_stale_upload_sessions(db, tmp_path, monkeypatch):
    import app.core.paths as paths
    from app.services import maintenance

    monkeypatch.setattr(paths, "uploads_root", lambda: tmp_path)

    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3)
    session = UploadSession(
        owner_id=_uniq("own"), filename="f", total_size=10, status="uploading"
    )
    db.add(session)
    await db.commit()
    await db.execute(
        update(UploadSession)
        .where(UploadSession.id == session.id)
        .values(updated_at=old)
    )
    await db.commit()
    chunk_dir = tmp_path / "chunks" / session.id
    chunk_dir.mkdir(parents=True)
    try:
        disabled = await maintenance.purge_stale_upload_sessions(
            session_factory=async_session, ttl_hours=0
        )
        assert disabled["removed_sessions"] == 0

        dry = await maintenance.purge_stale_upload_sessions(
            session_factory=async_session, ttl_hours=24, dry_run=True
        )
        assert dry["scanned"] >= 1

        real = await maintenance.purge_stale_upload_sessions(
            session_factory=async_session, ttl_hours=24
        )
        assert real["removed_sessions"] >= 1
        assert real["removed_chunk_dirs"] >= 1
    finally:
        await db.execute(delete(UploadSession).where(UploadSession.owner_id == session.owner_id))
        await db.commit()


@pytest.mark.asyncio
async def test_run_upload_gc(monkeypatch):
    import app.core.redis_client as rc
    from app.services import maintenance

    monkeypatch.setattr(settings, "upload_gc_enabled", False)
    assert await maintenance.run_upload_gc() == {}

    monkeypatch.setattr(settings, "upload_gc_enabled", True)
    monkeypatch.setitem(maintenance._LAST_UPLOAD_GC, "monotonic", time.monotonic())
    assert await maintenance.run_upload_gc() == {}

    monkeypatch.setitem(maintenance._LAST_UPLOAD_GC, "monotonic", 0.0)

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(rc, "acquire_lock", _none)
    assert await maintenance.run_upload_gc() == {}

    async def _tok(*a, **k):
        return "t"

    async def _release(*a, **k):
        return True

    async def _purge(*a, **k):
        return {"scanned": 1, "removed_sessions": 1, "removed_chunk_dirs": 1, "cutoff": "x"}

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)
    monkeypatch.setattr(maintenance, "purge_stale_upload_sessions", _purge)
    # 用远早于"现在"的节拍而不是 0.0：time.monotonic() 的起点依平台/容器
    # 而定（容器可能刚启动，值就小于 interval），0.0 不足以保证越过节流。
    monkeypatch.setitem(maintenance._LAST_UPLOAD_GC, "monotonic", -10**9)
    stats = await maintenance.run_upload_gc()
    assert stats["removed_sessions"] == 1


# ══════════════════════════════════════════════════════════════════════
# app/services/intent_service.py
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_create_intent_success_and_new_project(db, monkeypatch):
    from app.services import intent_service

    async def fake_parse(user_input, db_, owner_id=None, runtime_profile="flash"):
        return {
            "intent_type": "build",
            "confidence": 0.9,
            "semantic_context": {},
            "subtasks": [{"node_id": "n1"}],
        }

    monkeypatch.setattr(intent_service, "parse_intent", fake_parse)
    owner = _uniq("own")
    intent = await intent_service.create_intent(
        db, "做一个网站", owner_id=owner, new_project_name="新项目"
    )
    try:
        assert intent.status == "parsed"
        assert intent.project_id
        project = (
            await db.execute(select(Project).where(Project.id == intent.project_id))
        ).scalar_one()
        assert project.name == "新项目"
        await db.execute(delete(Project).where(Project.id == project.id))
        await db.commit()
    finally:
        await _purge_intent(db, intent.id)


@pytest.mark.asyncio
async def test_create_intent_failure_and_confidence(db, monkeypatch):
    from app.services import intent_service

    async def boom(*a, **k):
        raise RuntimeError("llm down")

    monkeypatch.setattr(intent_service, "parse_intent", boom)
    intent = await intent_service.create_intent(db, "x", owner_id=_uniq("own"))
    try:
        assert intent.status == "failed"
        assert intent.parsed["error"] == "llm down"
    finally:
        await _purge_intent(db, intent.id)

    async def fake_parse(*a, **k):
        return {"subtasks": [], "confidence": "high"}

    monkeypatch.setattr(intent_service, "parse_intent", fake_parse)
    intent2 = await intent_service.create_intent(db, "y", owner_id=_uniq("own"))
    try:
        assert intent2.confidence == 0.7
    finally:
        await _purge_intent(db, intent2.id)


@pytest.mark.asyncio
async def test_create_intent_cancelled(db, monkeypatch):
    from app.services import intent_service

    created_id = {}

    async def cancel(*a, **k):
        raise asyncio.CancelledError()

    monkeypatch.setattr(intent_service, "parse_intent", cancel)
    with pytest.raises(asyncio.CancelledError):
        await intent_service.create_intent(db, "z", owner_id=_uniq("own"))

    # 落库的意图应已被独立会话标记 failed
    rows = (
        await db.execute(
            select(Intent).where(Intent.user_input == "z").order_by(Intent.created_at.desc())
        )
    ).scalars().all()
    for row in rows:
        created_id[row.id] = row
    for rid in created_id:
        await _purge_intent(db, rid)


@pytest.mark.asyncio
async def test_mark_intent_failed_noop(db):
    from app.services import intent_service

    await intent_service._mark_intent_failed("missing-intent", "x")


@pytest.mark.asyncio
async def test_fail_stale_parsing_intents(db, monkeypatch):
    import app.core.redis_client as rc
    from app.services import intent_service

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(rc, "acquire_lock", _none)
    assert await intent_service.fail_stale_parsing_intents() == 0

    intent = Intent(user_input=_uniq("stale"), status="parsing", owner_id=None)
    db.add(intent)
    await db.commit()
    await db.execute(
        update(Intent)
        .where(Intent.id == intent.id)
        .values(created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1))
    )
    await db.commit()

    async def _tok(*a, **k):
        return "t"

    async def _release(*a, **k):
        return True

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)
    try:
        fixed = await intent_service.fail_stale_parsing_intents(max_age_minutes=10)
        assert fixed >= 1
    finally:
        await _purge_intent(db, intent.id)


# ══════════════════════════════════════════════════════════════════════
# app/services/task_service.py
# ══════════════════════════════════════════════════════════════════════


def _parsed_intent_payload(agent_type: str = "code") -> dict:
    return {
        "subtasks": [
            {
                "node_id": "n1",
                "agent_type": agent_type,
                "description": "write code",
                "dependencies": [],
                "priority": 3,
                "files": ["main.py"],
                "acceptance": ["ok"],
            }
        ],
        "project_spec": {"language": "python", "framework": "fastapi"},
        "constraints": {},
    }


async def _make_intent(db, parsed, owner_id: str | None = None) -> Intent:
    intent = Intent(
        user_input="build app",
        parsed=parsed,
        status="parsed",
        owner_id=owner_id if owner_id is not None else _uniq("own"),
        semantic_context={},
    )
    db.add(intent)
    await db.commit()
    await db.refresh(intent)
    return intent


async def _make_agent(db, agent_type: str = "code", status: str = "online") -> Agent:
    agent = Agent(
        name=_uniq("agent"),
        type=agent_type,
        model="",
        api_format="openai_chat",
        api_key_hash="",
        api_key_prefix="",
        base_url="",
        capabilities=[],
        description="cov",
        status=status,
        endpoint="",
        owner_id=None,
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


async def _purge_task_chain(db, task_id: str, intent_id: str, agent_ids: list[str]):
    await db.execute(delete(SubTask).where(SubTask.task_id == task_id))
    await db.execute(delete(Message).where(Message.session_id == f"team-{task_id}"))
    await db.execute(delete(Task).where(Task.id == task_id))
    await db.commit()
    await _purge_intent(db, intent_id)
    for aid in agent_ids:
        await db.execute(delete(Agent).where(Agent.id == aid))
    await db.commit()


@pytest.mark.asyncio
async def test_create_task_from_intent_error_branches(db):
    from app.services import task_service

    with pytest.raises(HTTPException) as exc:
        await task_service.create_task_from_intent(db, "missing")
    assert exc.value.status_code == 404

    not_parsed = await _make_intent(db, None)
    try:
        with pytest.raises(HTTPException) as exc2:
            await task_service.create_task_from_intent(db, not_parsed.id)
        assert exc2.value.status_code == 400
    finally:
        await _purge_intent(db, not_parsed.id)

    errored = await _make_intent(db, {"error": "boom", "subtasks": []})
    try:
        with pytest.raises(HTTPException) as exc3:
            await task_service.create_task_from_intent(db, errored.id)
        assert exc3.value.status_code == 400
    finally:
        await _purge_intent(db, errored.id)

    empty = await _make_intent(db, {"subtasks": []})
    try:
        with pytest.raises(HTTPException) as exc4:
            await task_service.create_task_from_intent(db, empty.id)
        assert exc4.value.status_code == 400
    finally:
        await _purge_intent(db, empty.id)


@pytest.mark.asyncio
async def test_create_task_from_intent_invalid_dag(db):
    from app.services import task_service

    parsed = _parsed_intent_payload()
    parsed["subtasks"][0]["dependencies"] = ["ghost"]
    intent = await _make_intent(db, parsed)
    try:
        with pytest.raises(HTTPException) as exc:
            await task_service.create_task_from_intent(db, intent.id)
        assert exc.value.status_code == 400
    finally:
        await _purge_intent(db, intent.id)


@pytest.mark.asyncio
async def test_create_task_no_agents_and_semantic_failure(db, monkeypatch):
    from app.services import task_service

    intent = await _make_intent(db, _parsed_intent_payload(), owner_id=None)
    task = None
    try:
        task = await task_service.create_task_from_intent(db, intent.id, owner_id=None)
        assert task.status == "pending"
        assert task.dag_definition["team"]["protocol"] == "centralized-cfp-v1"
    finally:
        if task is not None:
            await _purge_task_chain(db, task.id, intent.id, [])
        else:
            await _purge_intent(db, intent.id)


@pytest.mark.asyncio
async def test_create_task_with_agents_and_plan(db, monkeypatch):
    import app.core.agent_discovery as discovery
    import app.core.agent_metrics as metrics
    from app.services import task_service

    agent = await _make_agent(db, "code")
    plan_agent = await _make_agent(db, "plan")
    intent = await _make_intent(db, _parsed_intent_payload(), owner_id=None)

    seen = {"search": 0}

    def fake_search(desc, limit, ids):
        seen["search"] += 1
        return [(agent.id, 0.9)]

    async def fake_rates(ids):
        return {agent.id: 0.8}

    monkeypatch.setattr(discovery, "search_agents", fake_search)
    monkeypatch.setattr(metrics, "success_rates", fake_rates)

    task = None
    try:
        task = await task_service.create_task_from_intent(db, intent.id, owner_id=None)
        assert task.dag_definition["team"]["awards"]
        node_ids = [n["node_id"] for n in task.dag_definition["nodes"]]
        assert "plan_0" in node_ids
        assert seen["search"] >= 1
    finally:
        if task is not None:
            await _purge_task_chain(db, task.id, intent.id, [agent.id])

    # 语义检索与成功率均不可用 → 退化为默认分
    def boom_search(*a, **k):
        raise RuntimeError("index down")

    async def boom_rates(ids):
        raise RuntimeError("redis down")

    monkeypatch.setattr(discovery, "search_agents", boom_search)
    monkeypatch.setattr(metrics, "success_rates", boom_rates)
    intent2 = await _make_intent(db, _parsed_intent_payload(), owner_id=None)
    task2 = None
    try:
        task2 = await task_service.create_task_from_intent(db, intent2.id, owner_id=None)
        assert task2.dag_definition["nodes"]
    finally:
        if task2 is not None:
            await _purge_task_chain(db, task2.id, intent2.id, [agent.id])
        else:
            await _purge_intent(db, intent2.id)
        await db.execute(delete(Agent).where(Agent.id.in_([agent.id, plan_agent.id])))
        await db.commit()


@pytest.mark.asyncio
async def test_create_task_im_group_mode(db, monkeypatch):
    import app.core.agent_discovery as discovery
    import app.core.agent_metrics as metrics
    from app.services import task_service

    agent = await _make_agent(db, "code")
    monkeypatch.setattr(settings, "team_experiment_enabled", True)
    monkeypatch.setattr(
        discovery, "search_agents", lambda *a, **k: [(agent.id, 0.5)]
    )

    async def _rates(ids):
        return {}

    monkeypatch.setattr(metrics, "success_rates", _rates)
    intent = await _make_intent(db, _parsed_intent_payload(), owner_id=None)
    task = None
    try:
        task = await task_service.create_task_from_intent(
            db, intent.id, owner_id=None, team_mode="im_group"
        )
        team = task.dag_definition["team"]
        assert team["mode"] == "im_group"
        assert team["provisional"] is True
    finally:
        if task is not None:
            await _purge_task_chain(db, task.id, intent.id, [agent.id])
        else:
            await _purge_intent(db, intent.id)


@pytest.mark.asyncio
async def test_get_task(db, seed_users):
    from app.services import task_service

    with pytest.raises(HTTPException):
        await task_service.get_task(db, "missing")

    intent = await _make_intent(db, _parsed_intent_payload())
    task = Task(intent_id=intent.id, status="pending")
    db.add(task)
    await db.commit()
    await db.refresh(task)
    try:
        fetched = await task_service.get_task(db, task.id)
        assert fetched.id == task.id
    finally:
        await db.execute(delete(Task).where(Task.id == task.id))
        await db.commit()
        await _purge_intent(db, intent.id)


# ══════════════════════════════════════════════════════════════════════
# app/services/auth_service.py
# ══════════════════════════════════════════════════════════════════════


def test_auth_password_helpers():
    hashed = auth_service._hash_password("GoodPass123")
    assert auth_service._verify_password("GoodPass123", hashed) is True
    assert auth_service._verify_password("bad", hashed) is False
    assert auth_service._verify_password("a" * 73, hashed) is False
    assert auth_service._verify_password("GoodPass123", "not-hash") is False
    assert auth_service._login_lock_key("u", "") == "login:u:unknown"
    assert auth_service._hash_refresh_token("t") == auth_service._hash_refresh_token("t")


def test_auth_time_helpers():
    now = datetime.now(timezone.utc)
    assert auth_service._is_expired(now - timedelta(seconds=5)) is True
    assert auth_service._is_expired(now + timedelta(seconds=30)) is False
    naive_past = (now - timedelta(seconds=5)).replace(tzinfo=None)
    assert auth_service._is_expired(naive_past) is True
    assert auth_service._seconds_since(None) is None
    assert auth_service._seconds_since(now - timedelta(seconds=5)) >= 4
    assert auth_service._seconds_since(naive_past) >= 4


@pytest.mark.asyncio
async def test_auth_rate_limit_helpers(monkeypatch):
    from app.core.redis_client import RateLimitBackendUnavailable

    async def _raise(*a, **k):
        raise RateLimitBackendUnavailable()

    monkeypatch.setattr(auth_service, "rate_limit_count", _raise)
    with pytest.raises(HTTPException) as exc:
        await auth_service._failure_count("k", 300)
    assert exc.value.status_code == 503

    async def _five(*a, **k):
        return 5

    monkeypatch.setattr(auth_service, "_failure_count", _five)
    with pytest.raises(HTTPException) as exc2:
        await auth_service._check_login_rate_limit("u", "ip")
    assert exc2.value.status_code == 429

    async def _ip_only(key, window):
        return 999 if "login_ip" in key else 0

    monkeypatch.setattr(auth_service, "_failure_count", _ip_only)
    with pytest.raises(HTTPException) as exc3:
        await auth_service._check_risk_limits("ip", "dev")
    assert exc3.value.status_code == 429

    async def _dev_only(key, window):
        return 999 if "login_device" in key else 0

    monkeypatch.setattr(auth_service, "_failure_count", _dev_only)
    with pytest.raises(HTTPException) as exc4:
        await auth_service._check_risk_limits("ip", "dev")
    assert exc4.value.status_code == 429

    async def _zero(key, window):
        return 0

    monkeypatch.setattr(auth_service, "_failure_count", _zero)
    await auth_service._check_risk_limits("ip", "")

    async def _incr_raise(*a, **k):
        raise RateLimitBackendUnavailable()

    monkeypatch.setattr(auth_service, "rate_limit_incr", _incr_raise)
    with pytest.raises(HTTPException) as exc5:
        await auth_service._record_login_failure("u", "ip", "dev")
    assert exc5.value.status_code == 503

    with pytest.raises(HTTPException) as exc6:
        await auth_service._check_register_rate_limit("ip")
    assert exc6.value.status_code == 503

    async def _ten(*a, **k):
        return auth_service.MAX_REGISTER_PER_WINDOW

    monkeypatch.setattr(auth_service, "rate_limit_count", _ten)
    with pytest.raises(HTTPException) as exc7:
        await auth_service._check_register_rate_limit("ip")
    assert exc7.value.status_code == 429

    async def _zero_count(*a, **k):
        return 0

    async def _incr_raise2(*a, **k):
        raise RateLimitBackendUnavailable()

    monkeypatch.setattr(auth_service, "rate_limit_count", _zero_count)
    monkeypatch.setattr(auth_service, "rate_limit_incr", _incr_raise2)
    with pytest.raises(HTTPException) as exc8:
        await auth_service._check_register_rate_limit("ip")
    assert exc8.value.status_code == 503


def test_ensure_registration_allowed(monkeypatch):
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "registration_email_domains", "")
    auth_service._ensure_registration_allowed("")

    monkeypatch.setattr(settings, "allow_registration", False)
    monkeypatch.setattr(settings, "registration_invite_code", "")
    with pytest.raises(HTTPException) as exc:
        auth_service._ensure_registration_allowed("")
    assert exc.value.status_code == 403

    monkeypatch.setattr(settings, "registration_invite_code", "secret")
    with pytest.raises(HTTPException):
        auth_service._ensure_registration_allowed("", None)
    with pytest.raises(HTTPException):
        auth_service._ensure_registration_allowed("", "wrong")
    auth_service._ensure_registration_allowed("", "secret")

    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "registration_email_domains", "@example.com,corp.cn")
    with pytest.raises(HTTPException):
        auth_service._ensure_registration_allowed("a@other.com")
    auth_service._ensure_registration_allowed("a@example.com")
    auth_service._ensure_registration_allowed("a@corp.cn")
    with pytest.raises(HTTPException):
        auth_service._ensure_registration_allowed("no-at-sign")


@pytest.mark.asyncio
async def test_register_invalid_and_existing(db, monkeypatch):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _noop)

    with pytest.raises(HTTPException) as exc:
        await auth_service.register(db, _uniq("u"), "Pass@12345", "", email="bad")
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        await auth_service.register(db, "admin", "Pass@12345", "")
    assert exc2.value.status_code == 400


@pytest.mark.asyncio
async def test_register_normal_user(db, monkeypatch, seed_users):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _noop)
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "registration_email_domains", "")
    username = _uniq("normal")
    result = await auth_service.register(
        db, username, "Pass@12345", "", email="user@example.com", client_id=_uniq("ip")
    )
    user_id = result["user"].id
    try:
        assert result["user"].role == "user"
        assert result["access_token"] and result["refresh_token"]
        stored = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
        assert stored.username == username
    finally:
        await _purge_user(db, user_id)


@pytest.mark.asyncio
async def test_register_domain_and_closed(db, monkeypatch, seed_users):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _noop)
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "registration_email_domains", "example.com")
    with pytest.raises(HTTPException) as exc:
        await auth_service.register(
            db, _uniq("u"), "Pass@12345", "", email="x@other.com"
        )
    assert exc.value.status_code == 403

    monkeypatch.setattr(settings, "registration_email_domains", "")
    monkeypatch.setattr(settings, "allow_registration", False)
    monkeypatch.setattr(settings, "registration_invite_code", "")
    with pytest.raises(HTTPException) as exc2:
        await auth_service.register(db, _uniq("u"), "Pass@12345", "")
    assert exc2.value.status_code == 403


async def _disable_admins(db) -> None:
    await db.execute(update(User).where(User.role == "admin").values(status="disabled"))
    await db.commit()


async def _restore_admins(db) -> None:
    await db.execute(update(User).where(User.role == "admin").values(status="active"))
    await db.commit()


@pytest.mark.asyncio
async def test_register_first_admin_with_bootstrap(db, monkeypatch, seed_users):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _noop)
    monkeypatch.setattr(settings, "bootstrap_admin_token", "boot-secret")
    monkeypatch.setattr(settings, "allow_registration", True)
    await _disable_admins(db)
    await db.execute(delete(SystemConfig).where(SystemConfig.key == "bootstrap_admin"))
    await db.commit()
    user_id = None
    try:
        username = _uniq("firstadmin")
        with pytest.raises(HTTPException) as exc:
            await auth_service.register(
                db, username, "Pass@12345", "", client_id=_uniq("ip")
            )
        assert exc.value.status_code == 403

        with pytest.raises(HTTPException):
            await auth_service.register(
                db, _uniq("u"), "Pass@12345", "", bootstrap_token="wrong"
            )

        result = await auth_service.register(
            db, username, "Pass@12345", "", bootstrap_token="boot-secret",
            client_id=_uniq("ip"),
        )
        user_id = result["user"].id
        assert result["user"].role == "admin"
    finally:
        if user_id:
            await _purge_user(db, user_id)
        await db.execute(delete(SystemConfig).where(SystemConfig.key == "bootstrap_admin"))
        await db.commit()
        await _restore_admins(db)


@pytest.mark.asyncio
async def test_register_takeover_bootstrap(db, monkeypatch, seed_users):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(auth_service, "_check_register_rate_limit", _noop)
    monkeypatch.setattr(settings, "bootstrap_admin_token", "")
    monkeypatch.setattr(settings, "allow_registration", True)
    await _disable_admins(db)
    await db.execute(delete(SystemConfig).where(SystemConfig.key == "bootstrap_admin"))
    db.add(SystemConfig(key="bootstrap_admin", value="ghost-owner"))
    await db.commit()
    user_id = None
    try:
        result = await auth_service.register(
            db, _uniq("takeover"), "Pass@12345", "", client_id=_uniq("ip")
        )
        user_id = result["user"].id
        assert result["user"].role == "admin"
        row = (
            await db.execute(
                select(SystemConfig).where(SystemConfig.key == "bootstrap_admin")
            )
        ).scalar_one()
        assert row.value == result["user"].username
    finally:
        if user_id:
            await _purge_user(db, user_id)
        await db.execute(delete(SystemConfig).where(SystemConfig.key == "bootstrap_admin"))
        await db.commit()
        await _restore_admins(db)


@pytest.mark.asyncio
async def test_consume_totp_code_reuse_and_backend_error(db, monkeypatch):
    user = await _make_user(db)
    try:
        await auth_service._consume_totp_code(user.id, "123456")
        with pytest.raises(HTTPException) as exc:
            await auth_service._consume_totp_code(user.id, "123456")
        assert exc.value.status_code == 401

        import app.core.redis_client as rc

        async def _boom():
            raise RuntimeError("redis down")

        monkeypatch.setattr(rc, "get_redis", _boom)
        with pytest.raises(HTTPException) as exc2:
            await auth_service._consume_totp_code(user.id, "654321")
        assert exc2.value.status_code == 503
    finally:
        await _purge_user(db, user.id)


@pytest.mark.asyncio
async def test_login_failure_branches(db, monkeypatch):
    import app.core.ip_ban as ip_ban
    from app.services import device_risk

    async def _banned(ip):
        return True

    monkeypatch.setattr(ip_ban, "is_banned", _banned)
    with pytest.raises(HTTPException) as exc:
        await auth_service.login(db, "u", "p", client_id="ip")
    assert exc.value.status_code == 403
    monkeypatch.undo()

    async def _deny(db_, *, client_id, device_id):
        return {"level": "deny", "score": 100, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _deny)
    with pytest.raises(HTTPException) as exc2:
        await auth_service.login(
            db, _uniq("u"), "p", client_id=_uniq("ip"), device_id=_uniq("dev")
        )
    assert exc2.value.status_code == 403

    async def _medium(db_, *, client_id, device_id):
        return {"level": "medium", "score": 20, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _medium)
    with pytest.raises(HTTPException) as exc3:
        await auth_service.login(
            db, _uniq("u"), "p", client_id=_uniq("ip"), device_id=_uniq("dev")
        )
    assert exc3.value.status_code == 400
    assert exc3.value.detail["code"] == "captcha_required"

    import app.core.captcha as captcha

    async def _bad_captcha(cid, answer):
        return False

    monkeypatch.setattr(captcha, "verify_captcha", _bad_captcha)
    with pytest.raises(HTTPException) as exc4:
        await auth_service.login(
            db,
            _uniq("u"),
            "p",
            client_id=_uniq("ip"),
            device_id=_uniq("dev"),
            captcha_id="c",
            captcha_answer="1",
        )
    assert exc4.value.detail["code"] == "captcha_invalid"


@pytest.mark.asyncio
async def test_login_user_branches(db, monkeypatch):
    from app.services import device_risk

    async def _low(db_, *, client_id, device_id):
        return {"level": "low", "score": 0, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _low)

    # 未知用户
    with pytest.raises(HTTPException) as exc:
        await auth_service.login(
            db, _uniq("ghost"), "Wrong@123", client_id=_uniq("ip"), device_id=_uniq("dev")
        )
    assert exc.value.status_code == 401

    # 密码哈希为空
    no_hash = await _make_user(db, password_hash=None)
    try:
        with pytest.raises(HTTPException) as exc2:
            await auth_service.login(
                db, no_hash.username, "Any@123", client_id=_uniq("ip"),
                device_id=_uniq("dev"),
            )
        assert exc2.value.status_code == 401
    finally:
        await _purge_user(db, no_hash.id)

    # 错误密码
    user = await _make_user(db)
    try:
        with pytest.raises(HTTPException) as exc3:
            await auth_service.login(
                db, user.username, "Wrong@123", client_id=_uniq("ip"),
                device_id=_uniq("dev"),
            )
        assert exc3.value.status_code == 401

        # 禁用账户（密码正确）
        user.status = "disabled"
        await db.commit()
        with pytest.raises(HTTPException) as exc4:
            await auth_service.login(
                db, user.username, "Pass@12345", client_id=_uniq("ip"),
                device_id=_uniq("dev"),
            )
        assert exc4.value.status_code == 403
    finally:
        await _purge_user(db, user.id)

    # db 为 None
    with pytest.raises(HTTPException):
        await auth_service.login(
            None, _uniq("u"), "x", client_id=_uniq("ip"), device_id=""
        )


@pytest.mark.asyncio
async def test_login_mfa_branches(db, monkeypatch):
    from app.core.totp import _code_at, generate_secret
    from app.schemas.agent import encrypt_api_key
    from app.services import device_risk
    from app.services import recovery_code as recovery_service

    async def _low(db_, *, client_id, device_id):
        return {"level": "low", "score": 0, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _low)
    secret = generate_secret()
    enc = encrypt_api_key(secret)[0]

    # 未提供验证码
    user = await _make_user(db, mfa_enabled=True, mfa_secret=enc)
    try:
        with pytest.raises(HTTPException) as exc:
            await auth_service.login(
                db, user.username, "Pass@12345", client_id=_uniq("ip"),
                device_id=_uniq("dev"),
            )
        assert exc.value.detail["code"] == "mfa_required"

        # 6 位错误动态码
        with pytest.raises(HTTPException) as exc2:
            await auth_service.login(
                db, user.username, "Pass@12345", client_id=_uniq("ip"),
                device_id=_uniq("dev"), mfa_code="000000",
            )
        assert exc2.value.detail["code"] == "mfa_invalid"

        # 正确 TOTP
        # 码只算一次并复用同一枚字符串：每次重新 _code_at(...) 会读一次当前时间，
        # 恰好跨过 30s 步长时第二次拿到的是**另一枚**合法码，复用检测自然不会触发
        # （verify_code 还向后容忍一个窗口），用例会随机变红。
        mfa_code = _code_at(secret, int(time.time()))
        ok = await auth_service.login(
            db, user.username, "Pass@12345", client_id=_uniq("ip"),
            device_id=_uniq("dev"), mfa_code=mfa_code,
        )
        assert ok["access_token"]

        # 同一动态码重复使用 → 401 mfa_reused
        with pytest.raises(HTTPException) as exc3:
            await auth_service.login(
                db, user.username, "Pass@12345", client_id=_uniq("ip"),
                device_id=_uniq("dev"), mfa_code=mfa_code,
            )
        assert exc3.value.detail["code"] == "mfa_reused"
    finally:
        await _purge_user(db, user.id)

    # 恢复码作为 recovery_code
    user2 = await _make_user(db, mfa_enabled=True, mfa_secret=enc)
    codes = await recovery_service.generate(db, user2.id)
    try:
        result = await auth_service.login(
            db, user2.username, "Pass@12345", client_id=_uniq("ip"),
            device_id=_uniq("dev"), recovery_code=codes[0],
        )
        assert result["access_token"]
    finally:
        await _purge_user(db, user2.id)

    # 非 6 位 mfa_code 走恢复码兜底
    user3 = await _make_user(db, mfa_enabled=True, mfa_secret=enc)
    codes3 = await recovery_service.generate(db, user3.id)
    try:
        result3 = await auth_service.login(
            db, user3.username, "Pass@12345", client_id=_uniq("ip"),
            device_id=_uniq("dev"), mfa_code=codes3[0],
        )
        assert result3["access_token"]

        # 兜底的恢复码也无效 → mfa_invalid
        with pytest.raises(HTTPException):
            await auth_service.login(
                db, user3.username, "Pass@12345", client_id=_uniq("ip"),
                device_id=_uniq("dev"), mfa_code="bad-code",
            )
    finally:
        await _purge_user(db, user3.id)


@pytest.mark.asyncio
async def test_recover_login_branches(db, monkeypatch):
    import app.core.ip_ban as ip_ban
    from app.services import device_risk
    from app.services import recovery_code as recovery_service

    async def _banned(ip):
        return True

    monkeypatch.setattr(ip_ban, "is_banned", _banned)
    with pytest.raises(HTTPException) as exc:
        await auth_service.recover_login(db, "u", "p", "c")
    assert exc.value.status_code == 403
    monkeypatch.undo()

    async def _low(db_, *, client_id, device_id):
        return {"level": "low", "score": 0, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _low)

    with pytest.raises(HTTPException):
        await auth_service.recover_login(db, _uniq("ghost"), "p", "c", client_id=_uniq("ip"))

    user = await _make_user(db, mfa_enabled=True)
    codes = await recovery_service.generate(db, user.id)
    try:
        user.status = "disabled"
        await db.commit()
        with pytest.raises(HTTPException):
            await auth_service.recover_login(
                db, user.username, "Pass@12345", codes[0], client_id=_uniq("ip")
            )

        user.status = "active"
        await db.commit()
        result = await auth_service.recover_login(
            db, user.username, "Pass@12345", codes[0], client_id=_uniq("ip"),
            device_id=_uniq("dev"),
        )
        assert result["access_token"]
    finally:
        await _purge_user(db, user.id)

    async def _deny(db_, *, client_id, device_id):
        return {"level": "deny", "score": 100, "reasons": []}

    monkeypatch.setattr(device_risk, "assess", _deny)
    user2 = await _make_user(db)
    try:
        with pytest.raises(HTTPException) as exc2:
            await auth_service.recover_login(
                db, user2.username, "Pass@12345", "x", client_id=_uniq("ip")
            )
        assert exc2.value.status_code == 403
    finally:
        await _purge_user(db, user2.id)

    with pytest.raises(HTTPException):
        await auth_service.recover_login(None, _uniq("u"), "p", "c", client_id=_uniq("ip"))


@pytest.mark.asyncio
async def test_refresh_branches(db, seed_users):
    from app.core.jwt_utils import create_access_token, create_refresh_token

    admin, _normal = seed_users

    with pytest.raises(HTTPException):
        await auth_service.refresh(db, "not-a-jwt")

    access = create_access_token(
        admin.id, admin.role, admin.username or "", getattr(admin, "token_version", 0) or 0
    )
    with pytest.raises(HTTPException):
        await auth_service.refresh(db, access)

    orphan = create_refresh_token(admin.id)
    with pytest.raises(HTTPException):
        await auth_service.refresh(db, orphan)

    # sub 指向不存在的用户
    missing_user_token = create_refresh_token(_uniq("missing"))
    db.add(
        RefreshToken(
            user_id=admin.id,
            token=auth_service._hash_refresh_token(missing_user_token),
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1),
        )
    )
    await db.commit()
    try:
        with pytest.raises(HTTPException):
            await auth_service.refresh(db, missing_user_token)
    finally:
        await db.execute(
            delete(RefreshToken).where(
                RefreshToken.token == auth_service._hash_refresh_token(missing_user_token)
            )
        )
        await db.commit()


@pytest.mark.asyncio
async def test_refresh_states(db):
    from app.core.jwt_utils import create_refresh_token

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    user = await _make_user(db)
    try:
        # 已撤销且未轮换
        plain = create_refresh_token(user.id)
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(plain),
                expires_at=now + timedelta(days=1),
                revoked=True,
            )
        )
        # 已过期
        expired_token = create_refresh_token(user.id)
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(expired_token),
                expires_at=now - timedelta(days=1),
            )
        )
        # 重放：已撤销 + 有 rotated_at，另有活跃行
        replay_token = create_refresh_token(user.id)
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(replay_token),
                expires_at=now + timedelta(days=1),
                revoked=True,
                rotated_at=now,
            )
        )
        active = RefreshToken(
            user_id=user.id,
            token=_uniq("rt"),
            expires_at=now + timedelta(days=1),
        )
        # 正常刷新
        normal = create_refresh_token(user.id)
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(normal),
                expires_at=now + timedelta(days=1),
            )
        )
        db.add(active)
        await db.commit()

        with pytest.raises(HTTPException):
            await auth_service.refresh(db, plain)
        with pytest.raises(HTTPException):
            await auth_service.refresh(db, expired_token)

        # 正常轮换（必须在重放检测之前：重放会撤销该用户全部活跃 token）
        result = await auth_service.refresh(db, normal)
        assert result["access_token"] and result["refresh_token"]

        with pytest.raises(HTTPException) as exc:
            await auth_service.refresh(db, replay_token)
        assert exc.value.status_code == 401
        await db.refresh(active)
        assert active.revoked is True

        # 禁用账户（重新插入一条活跃 token，避免被上一轮重放撤销）
        disabled_token = create_refresh_token(user.id)
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(disabled_token),
                expires_at=now + timedelta(days=1),
            )
        )
        user.status = "disabled"
        await db.commit()
        with pytest.raises(HTTPException) as exc2:
            await auth_service.refresh(db, disabled_token)
        assert exc2.value.status_code == 403
    finally:
        await _purge_user(db, user.id)


@pytest.mark.asyncio
async def test_logout_change_reset_password(db):
    user = await _make_user(db)
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        token = _uniq("rt")
        db.add(
            RefreshToken(
                user_id=user.id,
                token=auth_service._hash_refresh_token(token),
                expires_at=now + timedelta(days=1),
            )
        )
        await db.commit()

        await auth_service.logout(db, token)
        row = (
            await db.execute(
                select(RefreshToken).where(
                    RefreshToken.token == auth_service._hash_refresh_token(token)
                )
            )
        ).scalar_one()
        assert row.revoked is True

        await auth_service.logout(db, "unknown-token")

        with pytest.raises(HTTPException) as exc:
            await auth_service.change_password(db, "missing", "a", "b")
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc2:
            await auth_service.change_password(db, user.id, "wrong", "New@12345")
        assert exc2.value.status_code == 400

        with pytest.raises(HTTPException) as exc3:
            await auth_service.change_password(db, user.id, "Pass@12345", "Pass@12345")
        assert exc3.value.status_code == 400

        before_version = user.token_version or 0
        result = await auth_service.change_password(
            db, user.id, "Pass@12345", "New@12345"
        )
        assert "密码已修改" in result["detail"]
        await db.refresh(user)
        assert (user.token_version or 0) == before_version + 1

        with pytest.raises(HTTPException) as exc4:
            await auth_service.reset_password(db, "missing")
        assert exc4.value.status_code == 404

        reset = await auth_service.reset_password(db, user.id)
        assert reset["temporary_password"].startswith("Tmp")
    finally:
        await _purge_user(db, user.id)


@pytest.mark.asyncio
async def test_mfa_service_branches(db):
    from app.core.totp import _code_at

    with pytest.raises(HTTPException):
        await auth_service.mfa_status(db, "missing")

    user = await _make_user(db)
    try:
        status = await auth_service.mfa_status(db, user.id)
        assert status["enabled"] is False

        with pytest.raises(HTTPException) as exc:
            await auth_service.mfa_enable(db, user.id, "123456")
        assert exc.value.status_code == 400

        with pytest.raises(HTTPException):
            await auth_service.mfa_disable(db, user.id, "123456")

        setup = await auth_service.mfa_setup(db, user.id)
        secret = setup["secret"]
        assert setup["otpauth_uri"].startswith("otpauth://totp/")

        with pytest.raises(HTTPException) as exc2:
            await auth_service.mfa_enable(db, user.id, "000000")
        assert exc2.value.status_code == 400

        enabled = await auth_service.mfa_enable(
            db, user.id, _code_at(secret, int(time.time()))
        )
        assert enabled["enabled"] is True

        with pytest.raises(HTTPException) as exc3:
            await auth_service.mfa_setup(db, user.id)
        assert exc3.value.status_code == 409

        with pytest.raises(HTTPException) as exc4:
            await auth_service.mfa_disable(db, user.id, "000000")
        assert exc4.value.status_code == 400

        disabled = await auth_service.mfa_disable(
            db, user.id, _code_at(secret, int(time.time()))
        )
        assert disabled["enabled"] is False
    finally:
        await _purge_user(db, user.id)

    # 用户存在但无密钥
    plain = await _make_user(db)
    try:
        with pytest.raises(HTTPException) as exc5:
            await auth_service.mfa_enable(db, plain.id, "123456")
        assert exc5.value.status_code == 400
        with pytest.raises(HTTPException) as exc6:
            await auth_service.mfa_disable(db, plain.id, "123456")
        assert exc6.value.status_code == 400
    finally:
        await _purge_user(db, plain.id)


@pytest.mark.asyncio
async def test_login_rate_limit_through_service(db, monkeypatch):
    async def _five(*a, **k):
        return auth_service.MAX_LOGIN_FAILURES

    monkeypatch.setattr(auth_service, "_failure_count", _five)
    with pytest.raises(HTTPException) as exc:
        await auth_service.login(db, "u", "p", client_id=_uniq("ip"))
    assert exc.value.status_code == 429


# ══════════════════════════════════════════════════════════════════════
# app/main.py
# ══════════════════════════════════════════════════════════════════════


def test_alembic_head_and_variants(monkeypatch):
    import alembic.script as script_mod

    assert main_mod._alembic_head()

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("no migrations")

    monkeypatch.setattr(script_mod, "ScriptDirectory", Boom)
    assert main_mod._alembic_head() is None

    class Multi:
        def __init__(self, *a, **k):
            pass

        def get_heads(self):
            return ["a", "b"]

    monkeypatch.setattr(script_mod, "ScriptDirectory", Multi)
    assert main_mod._alembic_head() is None


@pytest.mark.asyncio
async def test_check_schema_variants(monkeypatch):
    assert await main_mod._check_schema() is True

    monkeypatch.setattr(
        main_mod, "REQUIRED_TABLES", set(main_mod.REQUIRED_TABLES) | {"zz_missing"}
    )
    assert await main_mod._check_schema() is False
    monkeypatch.undo()

    monkeypatch.setattr(main_mod, "REQUIRED_COLUMNS", {"users": {"no_such_col"}})
    assert await main_mod._check_schema() is False
    monkeypatch.undo()

    monkeypatch.setattr(main_mod, "_alembic_head", lambda: None)
    assert await main_mod._check_schema() is True
    monkeypatch.undo()

    monkeypatch.setattr(main_mod, "_alembic_head", lambda: "deadbeef")
    assert await main_mod._check_schema() is False
    monkeypatch.undo()

    class BadEngine:
        def connect(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(main_mod, "engine", BadEngine())
    assert await main_mod._check_schema() is False


@pytest.mark.asyncio
async def test_health_endpoints_and_headers(monkeypatch):
    from app.main import app

    async def _ok():
        return {"status": "ok", "graph": "disabled"}

    monkeypatch.setattr(main_mod, "check_system_health", _ok)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.headers["X-Content-Type-Options"] == "nosniff"
        assert ready.headers["X-Frame-Options"] == "DENY"

        live = await client.get("/health/live")
        assert live.status_code == 200
        assert live.json()["status"] == "alive"

        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

    async def _degraded():
        return {"status": "degraded", "graph": "x"}

    monkeypatch.setattr(main_mod, "check_system_health", _degraded)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready2 = await client.get("/health/ready")
        assert ready2.status_code == 503
        assert ready2.json()["status"] == "not_ready"
        health2 = await client.get("/health")
        assert health2.json()["status"] == "degraded"


@pytest.mark.asyncio
async def test_global_exception_handler():
    from starlette.requests import Request

    request = Request({"type": "http", "method": "GET", "path": "/x", "headers": []})
    response = await main_mod.global_exception_handler(request, RuntimeError("boom"))
    assert response.status_code == 500
    assert json.loads(response.body)["detail"] == "服务器内部错误"


@pytest.mark.asyncio
async def test_warn_open_registration(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(main_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))

    monkeypatch.setattr(settings, "bootstrap_admin_token", "tok")
    await main_mod._warn_open_registration()
    assert not warnings

    monkeypatch.setattr(settings, "bootstrap_admin_token", "")

    class FakeScalar:
        def scalar(self):
            return 0

    class FakeResult:
        def scalar(self):
            return 0

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return FakeResult()

    monkeypatch.setattr(main_mod, "async_session", lambda: FakeSession())
    await main_mod._warn_open_registration()
    assert warnings

    warnings.clear()
    monkeypatch.setattr(main_mod, "is_production", lambda: True)
    with pytest.raises(RuntimeError):
        await main_mod._warn_open_registration()

    monkeypatch.setattr(main_mod, "is_production", lambda: False)
    monkeypatch.setattr(settings, "bootstrap_admin_token", "")

    class BoomSession:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(main_mod, "async_session", lambda: BoomSession())
    await main_mod._warn_open_registration()  # 异常被吞掉


async def _make_running_task(db, *, status="running", attempts=0, profile="flash"):
    intent = Intent(user_input=_uniq("taskintent"), status="parsed", parsed={"subtasks": []})
    db.add(intent)
    await db.commit()
    await db.refresh(intent)
    task = Task(
        intent_id=intent.id,
        status=status,
        runtime_profile=profile,
        dispatch_attempts=attempts,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    if status == "running":
        await db.execute(
            update(Task)
            .where(Task.id == task.id)
            .values(updated_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10))
        )
        await db.commit()
    return task, intent.id


async def _purge_task(db, task_id, intent_id):
    await db.execute(delete(SubTask).where(SubTask.task_id == task_id))
    await db.execute(delete(Task).where(Task.id == task_id))
    await db.commit()
    await db.execute(delete(Intent).where(Intent.id == intent_id))
    await db.commit()


@pytest.mark.asyncio
async def test_recover_orphan_tasks(db, monkeypatch):
    task, intent_id = await _make_running_task(db)
    try:
        async def _alive_true(tid):
            return True

        monkeypatch.setattr(main_mod, "task_heartbeat_alive", _alive_true)
        assert await main_mod.recover_orphan_tasks() == 0

        async def _alive_none(tid):
            return None

        monkeypatch.setattr(main_mod, "task_heartbeat_alive", _alive_none)
        assert await main_mod.recover_orphan_tasks() == 0

        async def _dead(tid):
            return False

        monkeypatch.setattr(main_mod, "task_heartbeat_alive", _dead)
        # 刚进入 running 的任务给一个心跳周期
        assert await main_mod.recover_orphan_tasks(min_idle_seconds=3600) == 0
    finally:
        await _purge_task(db, task.id, intent_id)


@pytest.mark.asyncio
async def test_requeue_orphan_paths(db, monkeypatch):
    import app.core.execution_router as router_mod
    import app.core.redis_client as rc

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(rc, "force_release_lock", _noop)
    monkeypatch.setattr(router_mod, "is_external_mode", lambda: False)

    dispatched = {"n": 0}

    async def _dispatch(task, preclaimed=False):
        dispatched["n"] += 1

    monkeypatch.setattr(router_mod, "dispatch_after_commit", _dispatch)

    task, intent_id = await _make_running_task(db, profile="flash", attempts=0)
    try:
        monkeypatch.setattr(settings, "orphan_requeue_enabled", True)
        assert await main_mod._requeue_or_fail_orphan(task.id) is True
        await db.refresh(task)
        assert task.status == "pending"
        assert dispatched["n"] == 1
    finally:
        await _purge_task(db, task.id, intent_id)

    # 任务不存在 / 状态不是 running
    assert await main_mod._requeue_or_fail_orphan("missing") is False
    pending, pending_intent = await _make_running_task(db, status="pending")
    try:
        assert await main_mod._requeue_or_fail_orphan(pending.id) is False
    finally:
        await _purge_task(db, pending.id, pending_intent)

    # 外部模式 + Pro：写 Outbox 命令
    pro_task, pro_intent = await _make_running_task(db, profile="pro", attempts=0)
    try:
        monkeypatch.setattr(router_mod, "is_external_mode", lambda: True)
        enqueued = {"n": 0}

        def _enqueue(session, task_obj, event_type, extra=None):
            enqueued["n"] += 1

        monkeypatch.setattr(router_mod, "enqueue_pro_command", _enqueue)
        assert await main_mod._requeue_or_fail_orphan(pro_task.id) is True
        assert enqueued["n"] == 1
    finally:
        await _purge_task(db, pro_task.id, pro_intent)

    # 外部模式 + Flash：推 Redis 队列
    flash_task, flash_intent = await _make_running_task(db, profile="flash", attempts=0)
    try:
        pushed = {"n": 0}

        async def _push(tid):
            pushed["n"] += 1
            return True

        monkeypatch.setattr(rc, "push_flash_task", _push)
        assert await main_mod._requeue_or_fail_orphan(flash_task.id) is True
        assert pushed["n"] == 1
    finally:
        await _purge_task(db, flash_task.id, flash_intent)


@pytest.mark.asyncio
async def test_requeue_orphan_failure_paths(db, monkeypatch):
    import app.core.execution_engine as engine_mod
    import app.core.execution_router as router_mod

    failed = {"n": 0}

    async def _fail(task_id, reason):
        failed["n"] += 1

    async def _finalize(session, task, status):
        return None

    monkeypatch.setattr(engine_mod, "_fail_task", _fail)
    monkeypatch.setattr(engine_mod, "_finalize_project", _finalize)
    monkeypatch.setattr(router_mod, "is_external_mode", lambda: False)

    task, intent_id = await _make_running_task(db, attempts=3)
    try:
        monkeypatch.setattr(settings, "orphan_requeue_enabled", True)
        monkeypatch.setattr(settings, "orphan_requeue_max_attempts", 3)
        assert await main_mod._requeue_or_fail_orphan(task.id) is True
        assert failed["n"] == 1
    finally:
        await _purge_task(db, task.id, intent_id)

    # 自动重投关闭 → 直接失败
    disabled_task, disabled_intent = await _make_running_task(db, attempts=0)
    try:
        monkeypatch.setattr(settings, "orphan_requeue_enabled", False)
        assert await main_mod._requeue_or_fail_orphan(disabled_task.id) is True
    finally:
        await _purge_task(db, disabled_task.id, disabled_intent)

    # 项目收敛异常被吞掉
    async def _finalize_boom(session, task, status):
        raise RuntimeError("settle failed")

    monkeypatch.setattr(engine_mod, "_finalize_project", _finalize_boom)
    boom_task, boom_intent = await _make_running_task(db, attempts=3)
    try:
        monkeypatch.setattr(settings, "orphan_requeue_enabled", True)
        assert await main_mod._requeue_or_fail_orphan(boom_task.id) is True
    finally:
        await _purge_task(db, boom_task.id, boom_intent)


@pytest.mark.asyncio
async def test_run_single_leader(monkeypatch):
    import app.core.redis_client as rc

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(rc, "acquire_lock", _none)
    called = {"n": 0}

    async def _action():
        called["n"] += 1

    await main_mod._run_single_leader("lock", 10, _action)
    assert called["n"] == 0

    async def _tok(*a, **k):
        return "t"

    released = {"n": 0}

    async def _release(*a, **k):
        released["n"] += 1
        return True

    monkeypatch.setattr(rc, "acquire_lock", _tok)
    monkeypatch.setattr(rc, "release_lock", _release)
    await main_mod._run_single_leader("lock", 10, _action)
    assert called["n"] == 1 and released["n"] == 1

    async def _boom():
        raise RuntimeError("action failed")

    with pytest.raises(RuntimeError):
        await main_mod._run_single_leader("lock", 10, _boom)
    assert released["n"] == 2


def _sleep_sequence(monkeypatch, passes: int):
    calls = {"n": 0}

    async def fake_sleep(delay):
        calls["n"] += 1
        if calls["n"] > passes:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)


@pytest.mark.asyncio
async def test_worker_registry_loop(monkeypatch):
    _sleep_sequence(monkeypatch, passes=2)
    monkeypatch.setattr(main_mod, "get_worker_count", lambda: 1)
    calls = {"n": 0}

    async def fake_refresh():
        calls["n"] += 1
        if calls["n"] == 1:
            return 2
        raise RuntimeError("registry down")

    monkeypatch.setattr(main_mod, "refresh_worker_registry", fake_refresh)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._worker_registry_loop()
    assert calls["n"] == 3

    async def cancel_refresh():
        raise asyncio.CancelledError

    monkeypatch.setattr(main_mod, "refresh_worker_registry", cancel_refresh)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._worker_registry_loop()


@pytest.mark.asyncio
async def test_orphan_watchdog_loop(monkeypatch):
    _sleep_sequence(monkeypatch, passes=1)

    async def fake_recover(*a, **k):
        return 2

    async def fake_leader(name, ttl, action):
        await action()

    monkeypatch.setattr(main_mod, "recover_orphan_tasks", fake_recover)
    monkeypatch.setattr(main_mod, "_run_single_leader", fake_leader)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._orphan_watchdog_loop()

    async def boom_leader(name, ttl, action):
        raise RuntimeError("watchdog down")

    monkeypatch.setattr(main_mod, "_run_single_leader", boom_leader)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._orphan_watchdog_loop()

    async def cancel_leader(name, ttl, action):
        raise asyncio.CancelledError

    monkeypatch.setattr(main_mod, "_run_single_leader", cancel_leader)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._orphan_watchdog_loop()


@pytest.mark.asyncio
async def test_autoscaler_loop(monkeypatch):
    import app.services.autoscaler as autoscaler

    _sleep_sequence(monkeypatch, passes=1)

    async def fake_leader(name, ttl, action):
        await action()

    monkeypatch.setattr(main_mod, "_run_single_leader", fake_leader)

    async def fake_eval(session):
        return None

    monkeypatch.setattr(autoscaler, "evaluate", fake_eval)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._autoscaler_loop()

    async def boom_eval(session):
        raise RuntimeError("autoscaler down")

    monkeypatch.setattr(autoscaler, "evaluate", boom_eval)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._autoscaler_loop()

    async def cancel_leader(name, ttl, action):
        raise asyncio.CancelledError

    monkeypatch.setattr(main_mod, "_run_single_leader", cancel_leader)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._autoscaler_loop()


@pytest.mark.asyncio
async def test_jwt_rotation_loop(monkeypatch):
    import app.core.jwt_keys as jwt_keys

    _sleep_sequence(monkeypatch, passes=2)
    calls = {"n": 0}

    def fake_rotate():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"old_kid": "a", "new_kid": "b"}
        raise RuntimeError("rotate failed")

    monkeypatch.setattr(jwt_keys, "rotate_if_due", fake_rotate)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._jwt_rotation_loop()
    assert calls["n"] == 2

    def cancel_rotate():
        raise asyncio.CancelledError

    monkeypatch.setattr(jwt_keys, "rotate_if_due", cancel_rotate)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._jwt_rotation_loop()


@pytest.mark.asyncio
async def test_message_cleanup_loop(monkeypatch):
    from app.services import maintenance, pro_retention

    _sleep_sequence(monkeypatch, passes=1)

    async def cleanup_boom():
        raise RuntimeError("cleanup failed")

    async def token_stats():
        return {"expired": 1, "stale_revoked": 2}

    async def upload_boom():
        raise RuntimeError("upload gc failed")

    async def pro_boom():
        raise RuntimeError("pro retention failed")

    monkeypatch.setattr(main_mod, "run_message_cleanup", cleanup_boom)
    monkeypatch.setattr(main_mod, "purge_refresh_tokens", token_stats)
    monkeypatch.setattr(maintenance, "run_upload_gc", upload_boom)
    monkeypatch.setattr(pro_retention, "run_pro_retention", pro_boom)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._message_cleanup_loop()

    async def cleanup_cancel():
        raise asyncio.CancelledError

    monkeypatch.setattr(main_mod, "run_message_cleanup", cleanup_cancel)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._message_cleanup_loop()

    async def token_cancel():
        raise asyncio.CancelledError

    async def cleanup_ok():
        return {}

    monkeypatch.setattr(main_mod, "run_message_cleanup", cleanup_ok)
    monkeypatch.setattr(main_mod, "purge_refresh_tokens", token_cancel)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._message_cleanup_loop()

    async def upload_cancel():
        raise asyncio.CancelledError

    monkeypatch.setattr(main_mod, "purge_refresh_tokens", token_stats)
    monkeypatch.setattr(maintenance, "run_upload_gc", upload_cancel)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._message_cleanup_loop()

    async def pro_cancel():
        raise asyncio.CancelledError

    monkeypatch.setattr(maintenance, "run_upload_gc", cleanup_ok)
    monkeypatch.setattr(pro_retention, "run_pro_retention", pro_cancel)
    with pytest.raises(asyncio.CancelledError):
        await main_mod._message_cleanup_loop()


def _patch_lifespan_deps(monkeypatch, *, workers=1, external=False):
    import app.core.execution_router as router_mod
    import app.core.redis_client as rc
    import app.core.role_sync as role_sync
    import app.pro.outbox as outbox
    import app.services.permission_registry as perm
    import app.workers.notification_worker as notification_worker

    monkeypatch.setattr(main_mod, "get_worker_count", lambda: workers)

    async def _true():
        return True

    monkeypatch.setattr(main_mod, "_check_schema", _true)

    async def _refresh():
        return workers

    monkeypatch.setattr(main_mod, "refresh_worker_registry", _refresh)

    async def _warn():
        return None

    monkeypatch.setattr(main_mod, "_warn_open_registration", _warn)

    async def _recover(*a, **k):
        return 2

    async def _fail_stale():
        return 3

    monkeypatch.setattr(main_mod, "recover_orphan_tasks", _recover)
    monkeypatch.setattr(main_mod, "fail_stale_parsing_intents", _fail_stale)
    monkeypatch.setattr(main_mod, "schedule_discovery_index_rebuild", lambda: None)

    async def _load_roles(session):
        return None

    async def _role_loop():
        return None

    monkeypatch.setattr(role_sync, "load_roles", _load_roles)
    monkeypatch.setattr(role_sync, "role_sync_loop", _role_loop)

    async def _seed(session):
        return None

    async def _ensure(session):
        return None

    async def _subscribe():
        return None

    monkeypatch.setattr(perm, "seed_builtin_points", _seed)
    monkeypatch.setattr(perm, "ensure_loaded", _ensure)
    monkeypatch.setattr(perm, "subscribe_invalidation", _subscribe)

    async def _noop_loop(*a, **k):
        return None

    for name in (
        "_orphan_watchdog_loop",
        "_worker_registry_loop",
        "_message_cleanup_loop",
        "_jwt_rotation_loop",
        "_autoscaler_loop",
    ):
        monkeypatch.setattr(main_mod, name, _noop_loop)

    monkeypatch.setattr(router_mod, "is_external_mode", lambda: external)
    monkeypatch.setattr(outbox, "relay_loop", _noop_loop)
    monkeypatch.setattr(notification_worker, "_main", _noop_loop)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(rc, "unregister_worker", _noop)
    monkeypatch.setattr(rc, "close_redis", _noop)


@pytest.mark.asyncio
async def test_lifespan_startup_shutdown(monkeypatch):
    _patch_lifespan_deps(monkeypatch, workers=1, external=False)
    async with main_mod.lifespan(main_mod.app):
        pass


@pytest.mark.asyncio
async def test_lifespan_multi_worker_redis_ok(monkeypatch):
    _patch_lifespan_deps(monkeypatch, workers=2, external=True)

    async def _redis_ok():
        return True, "ok"

    monkeypatch.setattr(main_mod, "redis_health_check", _redis_ok)
    async with main_mod.lifespan(main_mod.app):
        pass


@pytest.mark.asyncio
async def test_lifespan_multi_worker_redis_down(monkeypatch):
    _patch_lifespan_deps(monkeypatch, workers=2, external=True)

    async def _redis_bad():
        return False, "down"

    monkeypatch.setattr(main_mod, "redis_health_check", _redis_bad)
    with pytest.raises(RuntimeError):
        async with main_mod.lifespan(main_mod.app):
            pass


@pytest.mark.asyncio
async def test_lifespan_schema_failure(monkeypatch):
    async def _false():
        return False

    monkeypatch.setattr(main_mod, "_check_schema", _false)
    monkeypatch.setattr(main_mod, "get_worker_count", lambda: 1)
    with pytest.raises(RuntimeError):
        async with main_mod.lifespan(main_mod.app):
            pass


@pytest.mark.asyncio
async def test_lifespan_open_registration_rejects(monkeypatch):
    _patch_lifespan_deps(monkeypatch, workers=1, external=True)

    async def _raise():
        raise RuntimeError("no bootstrap token")

    monkeypatch.setattr(main_mod, "_warn_open_registration", _raise)
    with pytest.raises(RuntimeError):
        async with main_mod.lifespan(main_mod.app):
            pass


@pytest.mark.asyncio
async def test_lifespan_degraded_dependencies(monkeypatch):
    _patch_lifespan_deps(monkeypatch, workers=1, external=True)

    async def _recover_boom(*a, **k):
        raise RuntimeError("recover failed")

    async def _stale_boom():
        raise RuntimeError("stale failed")

    monkeypatch.setattr(main_mod, "recover_orphan_tasks", _recover_boom)
    monkeypatch.setattr(main_mod, "fail_stale_parsing_intents", _stale_boom)

    import app.core.role_sync as role_sync
    import app.services.permission_registry as perm

    async def _load_boom(session):
        raise RuntimeError("roles failed")

    async def _seed_boom(session):
        raise RuntimeError("perm failed")

    monkeypatch.setattr(role_sync, "load_roles", _load_boom)
    monkeypatch.setattr(perm, "seed_builtin_points", _seed_boom)
    async with main_mod.lifespan(main_mod.app):
        pass
