"""CI / 本地 E2E 前置：创建 admin 与 demo_user 两个演示账号。

仅用于测试库：已存在则跳过；admin 首次注册需要 X-Bootstrap-Token。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8010").rstrip("/")
BOOTSTRAP = os.getenv("BOOTSTRAP_ADMIN_TOKEN", "").strip()

ACCOUNTS = [
    ("admin", "Admin@12345", "系统管理员", True),
    ("demo_user", "Demo@12345", "演示用户", False),
]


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
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"{username}: registered ({resp.status})")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "ignore")
        if err.code == 400 and "已存在" in detail:
            print(f"{username}: already exists, skip")
            return
        raise SystemExit(f"{username}: register failed {err.code} {detail}")


def main() -> None:
    for username, password, nickname, need_token in ACCOUNTS:
        register(username, password, nickname, need_token)


if __name__ == "__main__":
    main()
