"""敏感信息脱敏工具。

IoA 信封中会携带 _llm_config（含解密后的 API Key）与 _skills 等内部控制字段，
这些内容不得落库或通过接口返回。
"""
from __future__ import annotations

import copy
from typing import Any

SENSITIVE_KEYS = {
    "api_key", "apikey", "token", "access_token", "refreshtoken", "refresh_token",
    "password", "secret", "authorization", "api_secret", "client_secret",
    "accesstoken", "client_id_secret", "privatekey", "private_key", "credential",
    "credentials", "cookie", "setcookie", "signature",
}


def _is_sensitive_key(key: str) -> bool:
    """规范化键名后判断是否为敏感字段。

    去掉 `-`/`_`/空格并转小写，使 api_secret / apiSecret / API-SECRET /
    access_token / accessToken / X-API-Key 等变体都能命中，避免明文泄露。
    """
    normalized = key.lower().replace("-", "").replace("_", "").replace(" ", "")
    if normalized in SENSITIVE_KEYS:
        return True
    # 凡是以 secret / token / key / password / credential 结尾的都视为敏感
    return normalized.endswith(("secret", "token", "key", "password", "credential"))


def redact_sensitive(value: Any) -> Any:
    """递归剔除以下划线开头的内部字段，并脱敏常见密钥字段。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.startswith("_"):
                continue
            if _is_sensitive_key(key_str):
                result[key_str] = "***"
                continue
            result[key_str] = redact_sensitive(item)
        return result
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive(item) for item in value]
    return copy.deepcopy(value)
