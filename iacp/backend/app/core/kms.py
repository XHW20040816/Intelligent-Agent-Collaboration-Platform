"""KMS 密钥源抽象：把 JWT 密钥环的存放位置从进程内解耦出来。

设计动机：jwt_keys.py 的环境变量密钥环（JWT_KEY_RING）轮换后无法持久化——
新密钥只存在于环境变量里，进程重启即丢失。引入 KMSProvider 后：

- ``file``（默认）：密钥环落在本地文件，等价于现状，自动轮换可用；
- ``env``：密钥环来自环境变量，只读，轮换由外部流程完成；
- ``encrypted_file``：密钥环在本地文件里以 AES-256-GCM 信封加密存放，
  加密密钥（KEK）来自 ``IACP_KMS_MASTER_KEY``，不落盘——轮换仍然自动，
  但拿到磁盘文件不足以离线还原签名密钥；
- ``remote``：把密钥环托管到外部 KMS（Vault Transit / 云 KMS 网关等），
  通过 HTTP 读写，进程内只保留短期缓存。

生产接入硬件 HSM 时，实现同一接口（load_ring/store_ring）注册即可，
应用代码不再关心密钥落在哪。``posture_issues()`` 在启动时把"仍然是明文
文件 / 只读环境变量 / 生产未启用 KMS"这些部署姿态打成告警，避免"以为接
了 KMS，其实还在读明文"。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Protocol

from loguru import logger


class KMSProvider(Protocol):
    """密钥环读写协议。store_ring 仅对可持久化后端有意义。"""

    name: str

    def load_ring(self) -> list[dict]:
        """返回密钥环条目列表（可能为空，由调用方回退单密钥）。"""
        ...

    def store_ring(self, entries: list[dict]) -> None:
        """持久化密钥环；只读后端抛 NotImplementedError。"""
        ...


class FileKMS:
    """本地文件密钥环：与 jwt_keys 的文件后端完全兼容。"""

    name = "file"

    def __init__(self, path: str) -> None:
        self.path = path

    def load_ring(self) -> list[dict]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except FileNotFoundError:
            return []
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(f"[KMS] 读取 {self.path} 失败: {exc}")
            return []

    def store_ring(self, entries: list[dict]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)


class EnvKMS:
    """环境变量密钥环：只读，轮换必须走外部密钥管理流程。"""

    name = "env"

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def load_ring(self) -> list[dict]:
        raw = (self.raw or "").strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError as exc:
            logger.warning(f"[KMS] JWT_KEY_RING 不是合法 JSON，忽略: {exc}")
            return []

    def store_ring(self, entries: list[dict]) -> None:
        raise NotImplementedError("env 密钥环只读，轮换请更新外部环境配置")


# ── 信封加密文件后端 ──────────────────────────────────────────────

_ENVELOPE_VERSION = 1
_MIN_PASSPHRASE_LEN = 16


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(str(text).encode("ascii"))


def _direct_key(raw: str) -> bytes | None:
    """主密钥本身就是 32 字节 base64 时直接当 AES 密钥用（便于对接 KMS 材料导出）。"""
    try:
        data = base64.b64decode(raw.encode("ascii"), validate=True)
    except Exception:
        return None
    return data if len(data) == 32 else None


def _derive_key(master: str, salt: bytes) -> bytes:
    """口令 → 32 字节 AEAD 密钥：HKDF-SHA256，salt 随文件落盘。"""
    raw = (master or "").strip()
    if not raw:
        raise RuntimeError(
            "未配置 IACP_KMS_MASTER_KEY：encrypted_file 后端需要加密主密钥"
        )
    direct = _direct_key(raw)
    if direct is not None:
        return direct
    if len(raw) < _MIN_PASSPHRASE_LEN:
        raise RuntimeError(
            f"IACP_KMS_MASTER_KEY 太短（至少 {_MIN_PASSPHRASE_LEN} 字符，或给 32 字节 base64）"
        )
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"iacp-jwt-kms-v1",
    ).derive(raw.encode("utf-8"))


class EncryptedFileKMS:
    """AES-256-GCM 信封加密的本地密钥环。

    落盘格式::

        {"v": 1, "alg": "AES-256-GCM", "kdf": "hkdf-sha256",
         "salt": "...", "nonce": "...", "ct": "...", "kek": "<sha256 前 16 位>"}

    兼容两种历史状态：
    - 文件仍是明文 JSON 数组 → 读取时告警并继续（下一次写入自动加密）；
    - 主密钥已轮换 → 用 ``prev`` 里的旧 KEK 解密，读取时告警提示重新写入。
    """

    name = "encrypted_file"

    def __init__(self, path: str, master_key: str = "", prev_keys: str = "") -> None:
        self.path = path
        self.master_key = master_key or ""
        self.prev_keys = [k.strip() for k in (prev_keys or "").split(",") if k.strip()]

    # -- 内部 ---------------------------------------------------------
    def _kek_id(self, salt: bytes) -> str:
        key = _derive_key(self.master_key, salt)
        return hashlib.sha256(key).hexdigest()[:16]

    def _decrypt(self, payload: dict) -> list[dict]:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt = _unb64(payload["salt"])
        nonce = _unb64(payload["nonce"])
        ct = _unb64(payload["ct"])
        last_error: Exception | None = None
        for candidate in [self.master_key, *self.prev_keys]:
            try:
                key = _derive_key(candidate, salt)
                plain = AESGCM(key).decrypt(nonce, ct, b"iacp-jwt-kms")
                data = json.loads(plain.decode("utf-8"))
                if not isinstance(data, list):
                    raise ValueError("解密结果不是密钥环数组")
                if candidate != self.master_key:
                    logger.warning(
                        "[KMS] 密钥环由旧主密钥解密成功：请尽快用新主密钥重新写入完成 KEK 轮换"
                    )
                return [item for item in data if isinstance(item, dict)]
            except (InvalidTag, ValueError, KeyError) as exc:
                last_error = exc
        raise ValueError(f"主密钥不匹配或密文被篡改: {last_error}")

    # -- 协议 ---------------------------------------------------------
    def load_ring(self) -> list[dict]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except FileNotFoundError:
            return []
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(f"[KMS] 读取 {self.path} 失败: {exc}")
            return []
        if isinstance(payload, list):
            # 历史明文环：不静默接受，但也不让进程起不来——下一次轮换即转为密文
            logger.warning(
                f"[KMS] {self.path} 是明文密钥环：请执行一次轮换或手动重写以启用加密"
            )
            return [item for item in payload if isinstance(item, dict)]
        if not isinstance(payload, dict) or payload.get("v") != _ENVELOPE_VERSION:
            logger.warning(f"[KMS] {self.path} 格式未知，忽略")
            return []
        try:
            entries = self._decrypt(payload)
        except Exception as exc:
            logger.error(f"[KMS] 密钥环解密失败，回退单密钥（{exc}）")
            return []
        return entries

    def store_ring(self, entries: list[dict]) -> None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        salt = os.urandom(16)
        nonce = os.urandom(12)
        key = _derive_key(self.master_key, salt)
        plain = json.dumps(entries, ensure_ascii=False).encode("utf-8")
        ct = AESGCM(key).encrypt(nonce, plain, b"iacp-jwt-kms")
        payload = {
            "v": _ENVELOPE_VERSION,
            "alg": "AES-256-GCM",
            "kdf": "hkdf-sha256",
            "salt": _b64(salt),
            "nonce": _b64(nonce),
            "ct": _b64(ct),
            "kek": hashlib.sha256(key).hexdigest()[:16],
        }
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)


class RemoteKMS:
    """远端 KMS 适配：GET/PUT 一份 JSON 密钥环（Vault / 云 KMS 网关通用形态）。

    约定：``GET <url>`` 返回数组或 ``{"entries": [...]}``；``PUT <url>`` 接收
    ``{"entries": [...]}``。鉴权用 Bearer token，超时短（5s）——KMS 不可用时
    由调用方回退单密钥并告警，而不是把整个登录链路拖死。
    """

    name = "remote"

    def __init__(self, url: str, token: str = "", timeout: float = 5.0) -> None:
        # 只允许 http/https：urllib 会接受 file:// 等任意 scheme，
        # 一旦 URL 来自环境变量（可被同容器内其它进程写），
        # file:// 就会把本地文件读进密钥环。这里在构造处直接拒绝，
        # 下面的 urlopen 因此只可能发起网络请求。
        parsed = urllib.parse.urlparse(url or "")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"KMS 地址必须是 http(s) 绝对地址，收到: {url!r}")
        self.url = url
        self.token = token
        self.timeout = max(0.5, float(timeout or 5.0))

    def _call(self, method: str, payload: dict | None = None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url, data=data, headers=headers, method=method)
        # scheme 已在 __init__ 限定为 http/https，不存在 file:// 读取本地文件的风险
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
            body = resp.read()
        if not body:
            return None
        return json.loads(body.decode("utf-8"))

    def load_ring(self) -> list[dict]:
        try:
            data = self._call("GET")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return []
            raise RuntimeError(f"远端 KMS 读取失败 HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"远端 KMS 不可达: {exc}") from exc
        entries = data.get("entries") if isinstance(data, dict) else data
        return [item for item in (entries or []) if isinstance(item, dict)]

    def store_ring(self, entries: list[dict]) -> None:
        try:
            self._call("PUT", {"entries": entries})
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"远端 KMS 写入失败 HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RuntimeError(f"远端 KMS 不可达: {exc}") from exc


def _ring_path() -> str:
    from app.config import settings

    return settings.jwt_keys_file or os.path.join(
        os.path.dirname(__file__), "..", "..", ".jwt_keys.json"
    )


def posture_issues() -> list[str]:
    """部署姿态自检：返回需要运维关注的密钥管理问题（空列表表示合规）。"""
    from app.config import settings

    provider = (settings.jwt_kms_provider or "").strip().lower()
    issues: list[str] = []
    if provider == "env":
        issues.append(
            "JWT 密钥环来自环境变量（只读）：轮换必须由外部流程改写环境并重启进程"
        )
    elif provider == "file":
        issues.append(
            "JWT 密钥环是明文文件：建议切换 JWT_KMS_PROVIDER=encrypted_file 或 remote"
        )
    elif provider == "encrypted_file" and not (settings.jwt_kms_master_key or "").strip():
        issues.append(
            "JWT_KMS_PROVIDER=encrypted_file 但未配置 IACP_KMS_MASTER_KEY：启动时会退回单密钥"
        )
    elif provider == "remote" and not (settings.jwt_kms_remote_url or "").strip():
        issues.append("JWT_KMS_PROVIDER=remote 但未配置 JWT_KMS_REMOTE_URL")
    elif not provider:
        issues.append(
            "未启用 KMS（JWT_KMS_PROVIDER 为空）：密钥环按文件/环境变量优先级读取，生产建议接 KMS/HSM"
        )
    if (settings.environment or "").lower() == "production" and settings.jwt_require_kms:
        if provider in ("", "env", "file"):
            issues.append(
                "生产环境要求 JWT_REQUIRE_KMS=true，但当前密钥源仍是 "
                f"{provider or '内置明文/环境变量'}：请改接 encrypted_file 或 remote"
            )
    return issues


def build_provider() -> KMSProvider | None:
    """按配置返回当前密钥源；未启用 KMS 时返回 None（走 jwt_keys 原逻辑）。"""
    from app.config import settings

    provider = (settings.jwt_kms_provider or "").strip().lower()
    if settings.jwt_require_kms and provider in ("", "env", "file"):
        raise RuntimeError(
            "JWT_REQUIRE_KMS=true：拒绝以明文/只读密钥源启动，请配置 encrypted_file 或 remote"
        )
    if provider == "file":
        return FileKMS(_ring_path())
    if provider in ("encrypted_file", "encrypted-file", "file_encrypted", "aes"):
        return EncryptedFileKMS(
            _ring_path(),
            master_key=settings.jwt_kms_master_key,
            prev_keys=settings.jwt_kms_master_key_prev,
        )
    if provider in ("remote", "http", "vault", "kms"):
        return RemoteKMS(
            settings.jwt_kms_remote_url,
            token=settings.jwt_kms_remote_token,
            timeout=settings.jwt_kms_remote_timeout,
        )
    if provider == "env":
        return EnvKMS(settings.jwt_key_ring)
    return None
