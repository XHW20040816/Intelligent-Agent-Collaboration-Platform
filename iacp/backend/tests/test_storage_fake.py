"""Fake OSS 后端与存储回收站语义（本机验证 OSS 分支逻辑）。"""
import uuid

import pytest

from app.services.storage import LocalStorage, StorageError
from app.services.storage_fake import FakeOssStorage


def test_fake_oss_put_and_signed_url():
    provider = FakeOssStorage()
    obj = provider.put_bytes("proj/a.tar.gz", b"data")
    assert provider.exists("proj/a.tar.gz")
    assert obj.url and obj.url.startswith("https://fake-bucket.oss.local/")
    assert "Signature=fake" in obj.url
    assert obj.backend == "fake-oss"


def test_fake_oss_trash_restore_flow():
    provider = FakeOssStorage()
    provider.put_bytes("proj/b.tar.gz", b"payload")
    result = provider.delete("proj/b.tar.gz", retention_days=7)
    assert result["trash_key"].startswith("trash/")
    assert not provider.exists("proj/b.tar.gz")
    items = provider.list_trash()
    assert any(i["key"] == "proj/b.tar.gz" for i in items)
    provider.restore("proj/b.tar.gz")
    assert provider.exists("proj/b.tar.gz")
    assert provider.list_trash() == []


def test_fake_oss_purge_expired(monkeypatch):
    provider = FakeOssStorage()
    provider.put_bytes("c.tar.gz", b"x")
    provider.delete("c.tar.gz", retention_days=0)
    # 把 purge_at 拨到过去
    key = next(iter(provider.trash))
    provider.trash[key]["purge_at"] = 0
    purged = provider.purge_expired()
    assert purged["purged"] == [key]
    assert provider.list_trash() == []


def test_fake_oss_missing_object_raises():
    provider = FakeOssStorage()
    with pytest.raises(StorageError):
        provider.delete("missing.tar.gz")
    with pytest.raises(StorageError):
        provider.restore("missing.tar.gz")


def test_local_storage_trash_manifest(tmp_path):
    provider = LocalStorage(tmp_path)
    provider.put_bytes("d/e.tar.gz", b"z")
    provider.delete("d/e.tar.gz")
    items = provider.list_trash()
    assert len(items) == 1
    assert items[0]["purge_at"] > 0
    provider.restore("d/e.tar.gz")
    assert provider.exists("d/e.tar.gz")


def test_build_storage_fake_backend(monkeypatch):
    from app.config import settings
    from app.services import storage as storage_mod

    monkeypatch.setattr(settings, "storage_backend", "fake")
    storage_mod.reset_storage()
    provider = storage_mod.get_storage()
    assert provider.backend == "fake-oss"
    storage_mod.reset_storage()
