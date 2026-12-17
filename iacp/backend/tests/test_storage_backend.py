# -*- coding: utf-8 -*-
"""存储后端（本地 / OSS）单元测试：不联网，OSS 用假 oss2 模块替身。"""
import sys
import types
from pathlib import Path

import pytest

from app.services import storage as storage_mod
from app.services.storage import (
    LocalStorage,
    OssStorage,
    StorageError,
    archive_directory,
    build_storage,
)


@pytest.fixture()
def local_store(tmp_path):
    return LocalStorage(tmp_path / "archive")


def test_local_put_and_read(local_store):
    obj = local_store.put_bytes("proj/demo.txt", b"hello")
    assert obj.backend == "local" and obj.size == 5
    assert obj.url is None, "本地后端不签发 URL，下载走 /projects 接口"
    assert (local_store.root / "proj" / "demo.txt").read_bytes() == b"hello"
    assert local_store.exists("proj/demo.txt")
    assert not local_store.exists("proj/missing.txt")


def test_local_rejects_path_escape(local_store):
    with pytest.raises(StorageError):
        local_store.put_bytes("../escape.txt", b"x")


def test_local_health_reports_writable(local_store):
    h = local_store.health()
    assert h["backend"] == "local" and h["writable"] is True


def test_local_lifecycle_rule_reports_unsupported(local_store):
    """local 后端没有桶级生命周期，接口必须如实返回 ok=False 而不是 AttributeError 500。"""
    res = local_store.setup_lifecycle_rule(5)
    assert res["ok"] is False and res["supported"] is False
    assert res["rule"] == "trash/5d" and "purge_expired" in res["detail"]


def test_local_health_reports_readonly(tmp_path, monkeypatch):
    root = tmp_path / "ro"
    root.mkdir()
    store = LocalStorage(root)

    def boom(self, data, encoding="utf-8"):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(Path, "write_text", boom)
    h = store.health()
    assert h["writable"] is False and "PermissionError" in h["detail"]


def test_oss_requires_full_config():
    with pytest.raises(StorageError) as exc:
        OssStorage(endpoint="https://oss-cn-beijing.aliyuncs.com", bucket="", access_key_id="ak",
                   access_key_secret="")
    assert "OSS_BUCKET" in str(exc.value)


def _install_fake_oss2(monkeypatch, calls):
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
            return f"https://{key}?sig=fake"

        def object_exists(self, key):
            return key.endswith("exists.bin")

        def get_bucket_info(self):
            return types.SimpleNamespace(location="oss-cn-beijing")

    mod.Auth = Auth
    mod.Bucket = Bucket
    monkeypatch.setitem(sys.modules, "oss2", mod)


def test_oss_put_prefix_and_presign(monkeypatch, tmp_path):
    calls = {}
    _install_fake_oss2(monkeypatch, calls)
    store = OssStorage("https://oss-cn-beijing.aliyuncs.com", "iacp-artifacts", "ak", "sk", prefix="iacp/")
    src = tmp_path / "a.bin"
    src.write_bytes(b"abc")
    obj = store.put_file("p1/a.bin", src)
    assert obj.backend == "oss" and obj.key == "iacp/p1/a.bin"
    assert obj.url.startswith("https://iacp/p1/a.bin")
    assert calls["puts"][0][0] == "iacp/p1/a.bin"
    assert store.exists("p1/exists.bin") and not store.exists("p1/no.bin")
    assert store.health()["region"] == "oss-cn-beijing"


def test_build_storage_unknown_backend(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "storage_backend", "s3")
    with pytest.raises(StorageError):
        build_storage()
    monkeypatch.setattr(settings, "storage_backend", "local")


def test_archive_directory_local(tmp_path, monkeypatch):
    src = tmp_path / "proj-1"
    src.mkdir()
    (src / "main.py").write_text("print(1)", encoding="utf-8")
    store = LocalStorage(tmp_path / "archive")
    obj = archive_directory(src, "projects", storage=store)
    assert obj.backend == "local"
    assert (store.root / obj.key).exists()
    assert obj.key.startswith("projects/") and obj.key.endswith(".tar.gz")


def test_storage_health_never_raises(monkeypatch):
    monkeypatch.setattr(storage_mod, "get_storage", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    h = storage_mod.storage_health()
    assert h["ok"] is False and "boom" in h["detail"]
