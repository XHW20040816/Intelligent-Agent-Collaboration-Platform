"""WebSocket 网络层握手攻击探测（真实 uvicorn + 真实 TCP）。

这里的价值不在"再测一遍 1008"，而在于验证只有真实握手才成立的细节：
拒绝是 HTTP 403 而不是被接受的连接、子协议是否回显、Cookie 与 Origin
是否按预期组合、跨用户事件是否真的收不到。

用一个进程内 uvicorn（lifespan=off）监听随机端口，探测脚本通过 TCP 连接，
覆盖 ASGI TestClient 无法证明的部分。
"""
from __future__ import annotations

import asyncio
import importlib.util
import time
import uuid
from pathlib import Path

import pytest
import uvicorn

BACKEND = Path(__file__).resolve().parents[1]
PROBE_PATH = BACKEND.parent / "scripts" / "ws_handshake_probe.py"


def _load_probe():
    spec = importlib.util.spec_from_file_location("ws_handshake_probe", PROBE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _serve(app):
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn 未能在 10s 内启动"
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


async def _seed_user(username: str):
    from app.db import async_session
    from app.models.user import User

    async with async_session() as db:
        user = User(
            id=f"ws-{uuid.uuid4().hex[:12]}",
            username=username,
            nickname="ws probe",
            role="user",
            status="active",
            token_version=0,
        )
        db.add(user)
        await db.commit()
        return user.id


@pytest.mark.asyncio
async def test_ws_handshake_attack_matrix_over_tcp(monkeypatch):
    from app.config import settings

    username = f"ws_probe_{uuid.uuid4().hex[:8]}"
    user_id = await _seed_user(username)
    probe = _load_probe()

    from app.main import app

    server, task, port = await _serve(app)
    base_url = f"http://127.0.0.1:{port}"
    try:
        evidence = await probe.run(
            base_url,
            username=username,
            include_isolation=True,
            include_limit=True,
        )
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=10)
        except asyncio.TimeoutError:  # pragma: no cover - 关不掉就留给进程退出
            task.cancel()
        monkeypatch.setattr(settings, "ws_max_connections_per_user", 5)

    assert evidence["ok"] is True, evidence
    by_case = {c["case"]: c for c in evidence["cases"]}
    # 拒绝必须是 HTTP 403（未 accept 就 close → 握手拒绝），不是"连上再踢"
    assert by_case["no_token"]["observed"].startswith("HTTP 403")
    assert by_case["query_token"]["observed"].startswith("HTTP 403")
    assert by_case["cross_site_origin"]["observed"].startswith("HTTP 403")
    assert by_case["bad_signature"]["observed"].startswith("HTTP 403")
    assert by_case["expired"]["observed"].startswith("HTTP 403")
    assert by_case["stale_token_version"]["observed"].startswith("HTTP 403")
    # 正常通道：Cookie 无子协议；子协议通道必须回显 iacp-auth
    assert "subprotocol=None" in by_case["valid_cookie"]["observed"]
    assert "subprotocol=iacp-auth" in by_case["valid_subprotocol"]["observed"]
    # 应用层隔离：订阅的是频道，必须按 owner 过滤
    assert by_case["cross_user_isolation"]["pass"] is True
    assert by_case["connection_limit"]["pass"] is True
    assert user_id  # 账号确实落库（探测 token 的 sub 指向它）
