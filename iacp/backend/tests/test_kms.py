"""KMS 密钥源抽象：文件/环境变量后端与提供商工厂。"""
import json

import pytest

from app.config import settings
from app.core import jwt_keys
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


# ─── jwt_keys 主链路接入 ─────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_jwt_cache():
    jwt_keys.reset_cache()
    yield
    jwt_keys.reset_cache()


def test_jwt_keys_loads_ring_through_file_kms(monkeypatch, tmp_path):
    """JWT_KMS_PROVIDER=file：密钥环读写经 KMS provider，encode/decode 闭环。"""
    ring_path = tmp_path / "ring.json"
    monkeypatch.setattr(settings, "jwt_kms_provider", "file")
    monkeypatch.setattr(settings, "jwt_keys_file", str(ring_path))
    entries = [
        {"kid": "old", "secret": "s" * 32, "active": False},
        {"kid": "new", "secret": "t" * 32, "active": True, "created_at": "2026-01-01T00:00:00+00:00"},
    ]
    written = jwt_keys.write_key_ring(entries)
    assert written == str(ring_path)

    ring = jwt_keys.key_ring()
    assert [k["kid"] for k in ring] == ["old", "new"]

    token = jwt_keys.encode({"sub": "u1", "type": "access"})
    assert jwt_keys.decode(token)["sub"] == "u1"

    # 落盘内容可被 FileKMS 直接读出（同一存储位置）
    assert FileKMS(str(ring_path)).load_ring()[0]["kid"] == "old"


def test_jwt_keys_env_kms_is_readonly(monkeypatch):
    """JWT_KMS_PROVIDER=env：环只读、write 抛 NotImplementedError、轮换显式跳过。"""
    ring_json = json.dumps([{"kid": "a", "secret": "s" * 32, "active": True}])
    monkeypatch.setattr(settings, "jwt_kms_provider", "env")
    monkeypatch.setattr(settings, "jwt_key_ring", ring_json)

    ring = jwt_keys.key_ring()
    assert ring[0]["kid"] == "a"
    assert jwt_keys.rotate_if_due() is None

    raised = False
    try:
        jwt_keys.write_key_ring([{"kid": "b", "secret": "x" * 32, "active": True}])
    except NotImplementedError:
        raised = True
    assert raised is True


def test_jwt_keys_without_kms_falls_back_to_single_secret(monkeypatch, tmp_path):
    """未启用 KMS：行为与接入前一致——退回单密钥 JWT_SECRET_KEY。"""
    monkeypatch.setattr(settings, "jwt_kms_provider", "")
    monkeypatch.setattr(settings, "jwt_key_ring", "")
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "ring.json"))

    token = jwt_keys.encode({"sub": "u2", "type": "access"})
    assert jwt_keys.decode(token)["sub"] == "u2"
    kid, secret = jwt_keys.signing_key()
    assert kid == jwt_keys.DEFAULT_KID
    assert secret == settings.jwt_secret_key
