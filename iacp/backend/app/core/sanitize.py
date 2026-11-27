"""敏感信息脱敏工具。

IoA 信封中会携带 _llm_config（含解密后的 API Key）与 _skills 等内部控制字段，
这些内容不得落库或通过接口返回。
"""
from __future__ import annotations

import copy
from typing import Any

SENSITIVE_KEYS = {
    "api_key", "apikey", "api-key", "token", "access_token", "refresh_token",
    "password", "secret", "authorization",
}


def redact_sensitive(value: Any) -> Any:
    """递归剔除以下划线开头的内部字段，并脱敏常见密钥字段。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.startswith("_"):
                continue
            if key_str.lower() in SENSITIVE_KEYS:
                result[key_str] = "***"
                continue
            result[key_str] = redact_sensitive(item)
        return result
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive(item) for item in value]
    return copy.deepcopy(value)
