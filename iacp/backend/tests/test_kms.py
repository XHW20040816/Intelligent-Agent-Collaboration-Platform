"""KMS 密钥源抽象：文件/环境变量后端与提供商工厂。"""
import json

from app.config import settings
from app.core.kms import EnvKMS, FileKMS, build_provider


def test_file_kms_roundtrip(tmp_path):
    provider = FileKMS(str(tmp_path / "ring.json"))
    assert provider.load_ring() == []
    entries = [{"kid": "k1", "secret": "s" * 32, "active": True}]
    provider.store_ring(entries)
    assert provider.load_ring() == entries


def test_file_kms_tolerates_corrupt_file(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("not-json", encoding="utf-8")
    provider = FileKMS(str(path))
    assert provider.load_ring() == []


def test_env_kms_read_only():
    provider = EnvKMS(json.dumps([{"kid": "a", "secret": "s", "active": True}]))
    ring = provider.load_ring()
    assert ring and ring[0]["kid"] == "a"
    try:
        provider.store_ring([])
        raised = False
    except NotImplementedError:
        raised = True
    assert raised is True
    assert EnvKMS("bad json").load_ring() == []
    assert EnvKMS("").load_ring() == []


def test_build_provider_dispatch(monkeypatch):
    monkeypatch.setattr(settings, "jwt_kms_provider", "")
    assert build_provider() is None
    monkeypatch.setattr(settings, "jwt_kms_provider", "env")
    monkeypatch.setattr(settings, "jwt_key_ring", "[]")
    assert build_provider().name == "env"
    monkeypatch.setattr(settings, "jwt_kms_provider", "file")
    monkeypatch.setattr(settings, "jwt_keys_file", "x.json")
    assert build_provider().name == "file"
