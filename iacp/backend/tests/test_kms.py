"""KMS 密钥源抽象：文件/环境变量/加密文件/远端后端与提供商工厂。"""
import base64
import json

import pytest

from app.config import settings
from app.core import jwt_keys
from app.core.kms import (
    EncryptedFileKMS,
    EnvKMS,
    FileKMS,
    RemoteKMS,
    build_provider,
    posture_issues,
)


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


# ─── 信封加密文件后端 ────────────────────────────────────────────────

_MASTER = "correct-horse-battery-staple-2026"


def test_encrypted_file_roundtrip_writes_ciphertext(tmp_path):
    path = tmp_path / "ring.enc.json"
    provider = EncryptedFileKMS(str(path), master_key=_MASTER)
    entries = [{"kid": "k1", "secret": "s" * 48, "active": True}]
    provider.store_ring(entries)

    raw = path.read_text(encoding="utf-8")
    assert "s" * 48 not in raw  # 磁盘上拿不到明文密钥
    payload = json.loads(raw)
    assert payload["v"] == 1 and payload["alg"] == "AES-256-GCM"
    assert payload["kek"]

    assert EncryptedFileKMS(str(path), master_key=_MASTER).load_ring() == entries


def test_encrypted_file_rejects_wrong_master_key(tmp_path):
    path = tmp_path / "ring.enc.json"
    EncryptedFileKMS(str(path), master_key=_MASTER).store_ring(
        [{"kid": "k1", "secret": "s" * 48, "active": True}]
    )
    assert EncryptedFileKMS(str(path), master_key="another-passphrase-123").load_ring() == []


def test_encrypted_file_detects_tampered_ciphertext(tmp_path):
    path = tmp_path / "ring.enc.json"
    EncryptedFileKMS(str(path), master_key=_MASTER).store_ring(
        [{"kid": "k1", "secret": "s" * 48, "active": True}]
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    ct = bytearray(base64.b64decode(payload["ct"]))
    ct[0] ^= 0xFF
    payload["ct"] = base64.b64encode(bytes(ct)).decode()
    path.write_text(json.dumps(payload), encoding="utf-8")

    # GCM 校验失败 → 不回退明文、不返回半份密钥环
    assert EncryptedFileKMS(str(path), master_key=_MASTER).load_ring() == []


def test_encrypted_file_accepts_legacy_plaintext_and_upgrades(tmp_path):
    path = tmp_path / "ring.json"
    legacy = [{"kid": "old", "secret": "s" * 48, "active": True}]
    path.write_text(json.dumps(legacy), encoding="utf-8")

    provider = EncryptedFileKMS(str(path), master_key=_MASTER)
    assert provider.load_ring() == legacy  # 读旧明文不炸，但会告警

    provider.store_ring(legacy)
    assert "s" * 48 not in path.read_text(encoding="utf-8")


def test_encrypted_file_supports_prev_key_rotation(tmp_path):
    path = tmp_path / "ring.enc.json"
    entries = [{"kid": "k1", "secret": "s" * 48, "active": True}]
    EncryptedFileKMS(str(path), master_key="old-master-key-2025").store_ring(entries)

    rotated = EncryptedFileKMS(
        str(path), master_key=_MASTER, prev_keys="old-master-key-2025,stale-key-2024"
    )
    assert rotated.load_ring() == entries
    rotated.store_ring(entries)
    # 重新写入后只用新主密钥即可解密
    assert EncryptedFileKMS(str(path), master_key=_MASTER).load_ring() == entries


def test_encrypted_file_requires_master_key(tmp_path):
    provider = EncryptedFileKMS(str(tmp_path / "ring.enc.json"), master_key="")
    with pytest.raises(RuntimeError):
        provider.store_ring([])
    # 未配置主密钥时读取不得 panic
    assert provider.load_ring() == []


def test_encrypted_file_accepts_32_byte_base64_key(tmp_path):
    key = base64.b64encode(b"k" * 32).decode()
    path = tmp_path / "ring.enc.json"
    EncryptedFileKMS(str(path), master_key=key).store_ring(
        [{"kid": "k1", "secret": "s" * 48, "active": True}]
    )
    assert EncryptedFileKMS(str(path), master_key=key).load_ring()[0]["kid"] == "k1"


# ─── 远端 KMS ────────────────────────────────────────────────────────


def test_remote_kms_get_put_protocol(monkeypatch):
    calls: list[tuple[str, dict | None]] = []
    provider = RemoteKMS("https://kms.example/ring", token="t0ken")

    def _fake_call(method, payload=None):
        calls.append((method, payload))
        if method == "GET":
            return {"entries": [{"kid": "r1", "secret": "s" * 48, "active": True}]}
        return {}

    monkeypatch.setattr(provider, "_call", _fake_call)
    assert provider.load_ring()[0]["kid"] == "r1"
    provider.store_ring([{"kid": "r2", "secret": "x" * 48, "active": True}])
    assert calls[1][0] == "PUT" and calls[1][1]["entries"][0]["kid"] == "r2"


def test_remote_kms_unreachable_raises_runtime_error(monkeypatch):
    import urllib.error

    provider = RemoteKMS("https://kms.example/ring", timeout=0.2)

    def _boom(*_a, **_k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    with pytest.raises(RuntimeError):
        provider.load_ring()


# ─── 工厂与姿态自检 ─────────────────────────────────────────────────


def test_build_provider_encrypted_and_remote(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "jwt_kms_provider", "encrypted_file")
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "k.json"))
    monkeypatch.setattr(settings, "jwt_kms_master_key", _MASTER)
    assert build_provider().name == "encrypted_file"

    monkeypatch.setattr(settings, "jwt_kms_provider", "remote")
    monkeypatch.setattr(settings, "jwt_kms_remote_url", "https://kms.example/ring")
    assert build_provider().name == "remote"


def test_jwt_require_kms_refuses_plaintext_sources(monkeypatch):
    monkeypatch.setattr(settings, "jwt_require_kms", True)
    monkeypatch.setattr(settings, "jwt_kms_provider", "file")
    with pytest.raises(RuntimeError):
        build_provider()
    with pytest.raises(RuntimeError):
        jwt_keys.key_ring()


def test_posture_issues_flag_plaintext_sources(monkeypatch):
    monkeypatch.setattr(settings, "jwt_kms_provider", "env")
    assert any("环境变量" in msg for msg in posture_issues())
    monkeypatch.setattr(settings, "jwt_kms_provider", "file")
    assert any("明文文件" in msg for msg in posture_issues())
    monkeypatch.setattr(settings, "jwt_kms_provider", "encrypted_file")
    monkeypatch.setattr(settings, "jwt_kms_master_key", "")
    assert any("IACP_KMS_MASTER_KEY" in msg for msg in posture_issues())
    monkeypatch.setattr(settings, "jwt_kms_master_key", _MASTER)
    assert posture_issues() == []


def test_remote_kms_rejects_non_http_scheme():
    """远端地址必须是 http(s) 绝对地址。

    urllib 会接受 file:// 与自定义 scheme：URL 一旦来自环境变量（同容器内
    其它进程可写），file:// 就能把本地文件读进密钥环。构造处直接拒绝，
    这条断言就是那道闸。
    """
    for bad in ("file:///etc/passwd", "ftp://kms.example/ring", "kms.example/ring", ""):
        with pytest.raises(ValueError):
            RemoteKMS(bad)
    # 合法的 https 地址不受影响
    assert RemoteKMS("https://kms.example/ring").name == "remote"
