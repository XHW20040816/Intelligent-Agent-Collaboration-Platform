"""KMS 密钥源抽象：把 JWT 密钥环的存放位置从进程内解耦出来。

设计动机：jwt_keys.py 的环境变量密钥环（JWT_KEY_RING）轮换后无法持久化——
新密钥只存在于环境变量里，进程重启即丢失。引入 KMSProvider 后：

- ``file``（默认）：密钥环落在本地文件，等价于现状，自动轮换可用；
- ``env``：密钥环来自环境变量，只读，轮换由外部流程完成；
- 生产接入云 KMS/HSM 时，实现同一接口（load_ring/store_ring）注册即可，
  应用代码不再关心密钥落在哪。

密钥始终不应长期停留在应用进程内存之外的可写明文位置，这是 KMS 化的
第一步：先收敛读写入口，再替换后端。
"""
from __future__ import annotations

import json
import os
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


def build_provider() -> KMSProvider | None:
    """按配置返回当前密钥源；未启用 KMS 时返回 None（走 jwt_keys 原逻辑）。"""
    from app.config import settings

    provider = (settings.jwt_kms_provider or "").strip().lower()
    if provider == "file":
        path = settings.jwt_keys_file or os.path.join(
            os.path.dirname(__file__), "..", "..", ".jwt_keys.json"
        )
        return FileKMS(path)
    if provider == "env":
        return EnvKMS(settings.jwt_key_ring)
    return None
