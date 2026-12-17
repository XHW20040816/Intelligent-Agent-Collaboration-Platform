"""CI / 本地 E2E 前置：创建 admin 与 demo_user 两个演示账号。

仅用于测试库：已存在则跳过；admin 首次注册需要 X-Bootstrap-Token。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlparse

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8010").rstrip("/")
BOOTSTRAP = os.getenv("BOOTSTRAP_ADMIN_TOKEN", "").strip()

# 演示默认口令只允许在本机测试库使用
_DEMO_DEFAULTS = {"admin": "Admin@12345", "demo_user": "Demo@12345"}

ACCOUNTS = [
    ("admin", os.getenv("ADMIN_PASSWORD", _DEMO_DEFAULTS["admin"]), "系统管理员", True),
    ("demo_user", os.getenv("DEMO_PASSWORD", _DEMO_DEFAULTS["demo_user"]), "演示用户", False),
]

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _guard_target() -> None:
    """非本机目标禁止使用演示默认口令。"""
    parsed = urlparse(API_BASE)
    # urllib 接受 file:// 等任意 scheme，API_BASE 来自环境变量，
    # 这里先卡死 http/https，下面的 urlopen 只可能发网络请求。
    if parsed.scheme not in ("http", "https"):
        raise SystemExit(f"API_BASE 必须是 http(s) 绝对地址，收到: {API_BASE!r}")
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return
    weak = [
        username
        for username, password, _nickname, _token in ACCOUNTS
        if password == _DEMO_DEFAULTS.get(username)
    ]
    if weak:
        raise SystemExit(
            f"拒绝在非本机目标 {API_BASE} 上使用演示默认口令（{', '.join(weak)}）："
            "请通过 ADMIN_PASSWORD / DEMO_PASSWORD 显式指定强口令。"
        )


def register(username: str, password: str, nickname: str, need_token: bool) -> None:
    body = json.dumps({"username": username, "password": password, "nickname": nickname}).encode()
    req = urllib.request.Request(
        f"{API_BASE}/api/v1/auth/register",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if need_token and BOOTSTRAP:
        req.add_header("X-Bootstrap-Token", BOOTSTRAP)
    try:
        # scheme 已由 _guard_target 限定为 http/https
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310
            print(f"{username}: registered ({resp.status})")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "ignore")
        if err.code == 400 and "已存在" in detail:
            print(f"{username}: already exists, skip")
            return
        raise SystemExit(f"{username}: register failed {err.code} {detail}") from err


def main() -> None:
    _guard_target()
    for username, password, nickname, need_token in ACCOUNTS:
        register(username, password, nickname, need_token)


if __name__ == "__main__":
    main()
