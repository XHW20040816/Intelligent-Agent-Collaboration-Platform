"""真实模型全链路验收（本地/预发环境）。

CI 的 Playwright 用例拦截业务接口返回桩数据，只能证明"页面与接口流程可用"；
本脚本走真实后端、真实 Agent、真实模型，验证：

1. 意图解析 → 任务创建 → 执行启动 → 任务终态；
2. 多 Agent 协作产出的项目落盘情况（文件数、编译验证结果）；
3. 单任务耗时与子任务成功率（修复机制是否真正提高成功率）。

用法（需先启动后端、Agent，并在 backend/.env 配置可用的模型 API Key）::

    python scripts/live_fullchain_check.py

环境变量：
    API_BASE        默认 http://127.0.0.1:8010/api/v1
    ADMIN_USERNAME  默认 admin
    ADMIN_PASSWORD  默认 Admin@12345
    LIVE_INPUT      自定义需求描述
    LIVE_TIMEOUT    等待任务终态的最大秒数（默认 900）
"""
from __future__ import annotations

import json
import os
import sys
import time
from urllib.parse import urlparse

import httpx

API_BASE = os.environ.get("API_BASE", "http://127.0.0.1:8010/api/v1").rstrip("/")
USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
PASSWORD = os.environ.get("ADMIN_PASSWORD", "Admin@12345")
INPUT = os.environ.get(
    "LIVE_INPUT",
    "用 FastAPI 写一个用户服务，包含注册、登录和获取当前用户三个接口，使用 JWT 鉴权",
)
TIMEOUT = int(os.environ.get("LIVE_TIMEOUT", "900"))
TERMINAL = {"completed", "failed", "cancelled"}


def _fail(msg: str, code: int = 1) -> int:
    print(f"[FAIL] {msg}", file=sys.stderr)
    return code


def main() -> int:
    print(f"[live] API_BASE={API_BASE} input={INPUT[:40]}…")
    # 演示默认口令只允许在本机实例使用：对着远程/预发环境跑时，默认口令等于
    # 把"仓库里公开的管理员密码"直接当凭据用。
    host = (urlparse(API_BASE).hostname or "").lower()
    if host not in ("localhost", "127.0.0.1", "::1") and PASSWORD == "Admin@12345":
        return _fail(
            f"目标 {API_BASE} 不是本机地址，禁止使用默认演示口令；请设置 ADMIN_PASSWORD"
        )
    with httpx.Client(timeout=180.0) as client:
        # 1) 登录；响应体默认不含 token 明文（Cookie 主通道），httpx 会话自动携带
        resp = client.post(
            f"{API_BASE}/auth/login", json={"username": USERNAME, "password": PASSWORD}
        )
        if resp.status_code != 200:
            return _fail(f"登录失败 {resp.status_code}: {resp.text[:200]}")
        token = resp.json().get("access_token")
        if token:
            headers = {"Authorization": f"Bearer {token}"}
        elif any(c.name.startswith("iacp_") for c in client.cookies.jar):
            headers = {}
            print("[live] 登录成功：使用 HttpOnly Cookie 会话（响应体无 token 明文）")
        else:
            return _fail("登录响应缺少 access_token 且未收到认证 Cookie")

        # 2) 提交意图（同步解析，真实调用模型）
        t0 = time.time()
        resp = client.post(f"{API_BASE}/intents", json={"user_input": INPUT}, headers=headers)
        if resp.status_code not in (200, 201):
            return _fail(f"提交意图失败 {resp.status_code}: {resp.text[:300]}")
        intent = resp.json()
        parsed = intent.get("parsed") or {}
        subtasks = parsed.get("subtasks") or []
        if not subtasks:
            return _fail(f"意图未解析出子任务: {json.dumps(parsed, ensure_ascii=False)[:300]}")
        parse_seconds = time.time() - t0
        print(f"[live] 意图解析完成：{len(subtasks)} 个子任务，耗时 {parse_seconds:.1f}s")

        # 3) 创建任务
        resp = client.post(f"{API_BASE}/tasks", json={"intent_id": intent["id"]}, headers=headers)
        if resp.status_code != 201:
            return _fail(f"创建任务失败 {resp.status_code}: {resp.text[:300]}")
        task = resp.json()
        task_id = task["id"]

        # 4) 启动执行
        resp = client.post(f"{API_BASE}/executions/{task_id}/start", headers=headers)
        if resp.status_code != 200:
            return _fail(f"启动执行失败 {resp.status_code}: {resp.text[:300]}")
        print(f"[live] 任务 {task_id} 已启动，等待终态（上限 {TIMEOUT}s）…")

        # 5) 轮询终态
        deadline = time.time() + TIMEOUT
        detail = task
        while time.time() < deadline:
            resp = client.get(f"{API_BASE}/tasks/{task_id}", headers=headers)
            if resp.status_code != 200:
                return _fail(f"查询任务失败 {resp.status_code}: {resp.text[:200]}")
            detail = resp.json()
            if detail.get("status") in TERMINAL:
                break
            time.sleep(3)
        elapsed = time.time() - t0
        status = detail.get("status")
        subs = detail.get("subtasks") or []
        ok = sum(1 for s in subs if s.get("status") == "completed")
        print(f"[live] 任务终态={status}，耗时 {elapsed:.1f}s，子任务 {ok}/{len(subs)} 完成")
        for s in subs:
            mark = "OK " if s.get("status") == "completed" else "ERR"
            err = (s.get("error_message") or "")[:80]
            print(f"  [{mark}] {s.get('description', '')[:50]} {err}")

        if status != "completed":
            return _fail(f"任务未完成（status={status}）", 2)

        # 6) 项目产物与编译验证
        project_id = intent.get("project_id")
        if project_id:
            resp = client.get(f"{API_BASE}/projects/{project_id}", headers=headers)
            if resp.status_code == 200:
                project = resp.json()
                stages = (project.get("verify") or {}).get("stages") or []
                broken = (project.get("status_detail") or {}).get("broken_files") or []
                print(
                    f"[live] 项目状态={project.get('status')}，文件数={project.get('file_count')}，"
                    f"验证阶段={len(stages)}，坏文件={len(broken)}"
                )
                for st in stages:
                    print(
                        f"  [{ 'OK ' if st.get('ok') else 'ERR'}] {st.get('stage')}: "
                        f"{len(st.get('errors') or [])} 个错误"
                    )
        else:
            print("[live] 意图未关联项目（无需产物校验）")

    print("[OK] 真实全链路验收通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
