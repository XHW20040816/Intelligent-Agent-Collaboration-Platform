"""WebSocket 握手的网络层攻击探测（不是 TestClient 的 ASGI 模拟）。

为什么单独写这个：ASGI TestClient 直接调用应用对象，绕过了真实 HTTP
升级过程——`Sec-WebSocket-Protocol` 的协商、Cookie 头、Origin 头、拒绝时
返回的是 HTTP 403 还是 WS 1008，这些只有在真实 TCP 握手上才成立。安全
结论如果只在模拟层成立，等于没验证。

探测用例（全部对真实 uvicorn 发起 TCP 握手）：

  no_token            无 Cookie、无子协议                 → 拒绝
  query_token         `?token=<valid>`（URL 传令牌）        → 拒绝
  garbage_token       子协议里塞随机串                      → 拒绝
  wrong_type          refresh token 冒充 access             → 拒绝
  bad_signature       kid 正确、签名密钥错误                → 拒绝
  expired             已过期 access token                   → 拒绝
  stale_token_version 改密前旧 token（tv 落后）              → 拒绝
  cross_site_origin   有效 Cookie + 非白名单 Origin          → 拒绝
  valid_cookie        有效 Cookie + 同源 Origin              → 接受，无子协议
  valid_subprotocol   有效 token 走 `iacp-auth, <token>`     → 接受并回显 iacp-auth
  cross_user_isolation 订阅他人任务事件                      → 收不到（需 --isolation）
  connection_limit    同一账号超过连接上限                    → 拒绝（需 --limit）

用法（需在 backend 目录、DB/Redis 可达）：

    python scripts/ws_handshake_probe.py --base-url http://127.0.0.1:8000

输出 JSON 证据，`ok=true` 表示所有启用用例符合预期。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 允许从仓库根目录直接执行；仍以 backend 的 .env / 模块为准
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import jwt  # noqa: E402
import websockets  # noqa: E402
from websockets.exceptions import InvalidStatus  # noqa: E402

from app.config import settings  # noqa: E402
from app.core import jwt_keys  # noqa: E402


class ProbeDenied(RuntimeError):
    """握手被拒绝，携带 HTTP 状态码与响应体片段。"""

    def __init__(self, status: int, body: str = ""):
        super().__init__(f"handshake denied: HTTP {status}")
        self.status = status
        self.body = body


def _token(payload: dict) -> str:
    return jwt_keys.encode(payload)


def _base_payload(user) -> dict:
    return {
        "sub": user.id,
        "type": "access",
        "role": user.role,
        "tv": int(user.token_version or 0),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
    }


def _ws_url(base_url: str, path: str = "/api/v1/ws") -> str:
    base = base_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    return base + path


async def _connect(
    url: str,
    *,
    headers: dict | None = None,
    subprotocols: list[str] | None = None,
    timeout: float = 5.0,
):
    try:
        return await websockets.connect(
            url,
            additional_headers=headers or {},
            subprotocols=subprotocols,
            open_timeout=timeout,
            close_timeout=1,
        )
    except InvalidStatus as exc:
        body = ""
        try:
            body = exc.response.body.decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001 - 证据字段尽力而为
            pass
        raise ProbeDenied(exc.response.status_code, body) from exc


async def _expect_denied(
    name: str,
    url: str,
    *,
    headers: dict | None = None,
    subprotocols: list[str] | None = None,
    timeout: float = 5.0,
) -> dict:
    started = time.time()
    try:
        ws = await _connect(
            url, headers=headers, subprotocols=subprotocols, timeout=timeout
        )
    except ProbeDenied as exc:
        return {
            "case": name,
            "expected": "denied",
            "observed": f"HTTP {exc.status}",
            "pass": exc.status in (401, 403),
            "detail": exc.body,
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - 握手协议错误也算拒绝
        handshake_error = "handshake" in type(exc).__name__.lower()
        return {
            "case": name,
            "expected": "denied",
            "observed": type(exc).__name__,
            "pass": handshake_error,
            "detail": str(exc)[:200],
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    await ws.close()
    return {
        "case": name,
        "expected": "denied",
        "observed": "accepted",
        "pass": False,
        "detail": "握手被接受，攻击用例未生效",
        "elapsed_ms": round((time.time() - started) * 1000),
    }


async def _expect_accepted(
    name: str,
    url: str,
    *,
    headers: dict | None = None,
    subprotocols: list[str] | None = None,
    expect_subprotocol: str | None = None,
) -> dict:
    started = time.time()
    try:
        ws = await _connect(url, headers=headers, subprotocols=subprotocols)
    except Exception as exc:  # noqa: BLE001
        return {
            "case": name,
            "expected": "accepted",
            "observed": f"denied: {type(exc).__name__}",
            "pass": False,
            "detail": str(exc)[:200],
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    try:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        subprotocol = ws.subprotocol
        ok = first.get("type") == "snapshot" and subprotocol == expect_subprotocol
        return {
            "case": name,
            "expected": "accepted"
            + (f" + subprotocol {expect_subprotocol}" if expect_subprotocol else ""),
            "observed": f"snapshot, subprotocol={subprotocol}",
            "pass": bool(ok),
            "detail": f"snapshot tasks={len(first.get('tasks') or [])}",
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    finally:
        await ws.close()


async def _isolation_case(url: str, headers: dict, own_task_id: str, other_task_id: str) -> dict:
    from app.core.redis_client import publish_task_status

    started = time.time()
    ws = await _connect(url, headers=headers)
    try:
        await asyncio.wait_for(ws.recv(), timeout=5)  # snapshot
        await publish_task_status(other_task_id, "running", {"owner_id": "someone-else"})
        leaked = False
        try:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.8))
            leaked = msg.get("task_id") == other_task_id
        except asyncio.TimeoutError:
            leaked = False

        await publish_task_status(own_task_id, "running", {"owner_id": "self"})
        received_own = False
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.time())))
            except asyncio.TimeoutError:
                break
            if msg.get("task_id") == own_task_id:
                received_own = True
                break
        return {
            "case": "cross_user_isolation",
            "expected": "他人事件不可见 + 自己事件可见",
            "observed": f"leaked={leaked}, own={received_own}",
            "pass": (not leaked) and received_own,
            "detail": "普通用户订阅的是频道而不是任务，必须在应用层按 owner 过滤",
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    finally:
        await ws.close()


async def _limit_case(url: str, headers: dict, user_id: str, timeout: float = 5.0) -> dict:
    from app.core.redis_client import get_redis

    original = settings.ws_max_connections_per_user
    settings.ws_max_connections_per_user = 1
    try:
        # 清掉上一次探测残留的名额，否则"上限 1"会被旧连接占满而误判
        try:
            redis = await get_redis()
            await redis.delete("ws:conn:" + str(user_id))
        except Exception:  # noqa: BLE001 - 清不掉就让真实逻辑说话
            pass
        first = await _connect(url, headers=headers, timeout=timeout)
        await asyncio.wait_for(first.recv(), timeout=5)
        denied = await _expect_denied(
            "connection_limit", url, headers=headers, timeout=timeout
        )
        await first.close()
        return denied
    finally:
        settings.ws_max_connections_per_user = original
        try:
            redis = await get_redis()
            await redis.delete("ws:conn:" + str(user_id))
        except Exception:  # noqa: BLE001
            pass


async def _load_user(username: str):
    from sqlalchemy import select

    from app.db import async_session
    from app.models.user import User

    async with async_session() as db:
        row = (
            await db.execute(select(User).where(User.username == username).limit(1))
        ).scalars().first()
    if row is None:
        raise SystemExit(f"账号不存在: {username}（先注册或改 --username）")
    if row.status != "active":
        raise SystemExit(f"账号已禁用: {username}")
    return row


async def _ensure_task(owner_id: str) -> tuple[str, str]:
    """为隔离用例准备两条任务：一条自己的、一条他人的。"""
    from sqlalchemy import select

    from app.db import async_session
    from app.models.task import Task

    async with async_session() as db:
        own = (
            await db.execute(select(Task.id).where(Task.owner_id == owner_id).limit(1))
        ).scalar_one_or_none()
        if own is None:
            own = f"ws-probe-own-{uuid.uuid4().hex[:10]}"
            db.add(
                Task(
                    id=own,
                    owner_id=owner_id,
                    status="pending",
                    runtime_profile="flash",
                    dag_definition={},
                )
            )
        other = f"ws-probe-other-{uuid.uuid4().hex[:10]}"
        db.add(
            Task(
                id=other,
                owner_id=f"not-{owner_id}",
                status="pending",
                runtime_profile="flash",
                dag_definition={},
            )
        )
        await db.commit()
    return own, other


def _headers(token: str | None, origin: str | None = None) -> dict:
    headers: dict[str, str] = {}
    if token:
        headers["Cookie"] = f"iacp_access_token={token}"
    if origin:
        headers["Origin"] = origin
    return headers


async def run(
    base_url: str,
    *,
    username: str = "demo_user",
    include_isolation: bool = False,
    include_limit: bool = False,
    timeout: float = 5.0,
) -> dict:
    user = await _load_user(username)
    valid = _token(_base_payload(user))
    url = _ws_url(base_url)
    origin = base_url.rstrip("/")
    cases: list[dict] = []

    # 无凭据
    cases.append(await _expect_denied("no_token", url, timeout=timeout))
    # URL 传 token 已废弃：必须拒绝，否则令牌会进代理日志/浏览器历史
    cases.append(
        await _expect_denied("query_token", f"{url}?token={valid}", timeout=timeout)
    )
    # 子协议乱填
    cases.append(
        await _expect_denied(
            "garbage_token",
            url,
            subprotocols=["iacp-auth", "not-a-jwt"],
            timeout=timeout,
        )
    )
    # refresh token 冒充 access
    refresh_payload = _base_payload(user) | {"type": "refresh"}
    cases.append(
        await _expect_denied(
            "wrong_type",
            url,
            subprotocols=["iacp-auth", _token(refresh_payload)],
            timeout=timeout,
        )
    )
    # 签名错误但 kid 正确：密钥环必须逐把试，不能只看 kid 放行
    kid, _secret = jwt_keys.signing_key()
    forged = jwt.encode(
        _base_payload(user),
        "definitely-not-the-signing-key",
        algorithm=settings.jwt_algorithm,
        headers={"kid": kid},
    )
    cases.append(
        await _expect_denied(
            "bad_signature", url, subprotocols=["iacp-auth", forged], timeout=timeout
        )
    )
    # 过期 token
    expired_payload = _base_payload(user) | {
        "exp": datetime.now(timezone.utc) - timedelta(minutes=1)
    }
    cases.append(
        await _expect_denied(
            "expired",
            url,
            subprotocols=["iacp-auth", _token(expired_payload)],
            timeout=timeout,
        )
    )
    # 改密后旧 token：tv 落后必须失效
    stale_payload = _base_payload(user) | {"tv": int(user.token_version or 0) + 1}
    cases.append(
        await _expect_denied(
            "stale_token_version",
            url,
            subprotocols=["iacp-auth", _token(stale_payload)],
            timeout=timeout,
        )
    )
    # 跨站 Origin + 有效 Cookie：WS 握手不受 SameSite 保护，必须自己拦
    cases.append(
        await _expect_denied(
            "cross_site_origin",
            url,
            headers=_headers(valid, origin="https://evil.example"),
            timeout=timeout,
        )
    )
    # 正常 Cookie 主通道
    cases.append(
        await _expect_accepted(
            "valid_cookie",
            url,
            headers=_headers(valid, origin=origin),
        )
    )
    # 正常子协议通道（非浏览器 Agent/测试客户端）
    cases.append(
        await _expect_accepted(
            "valid_subprotocol",
            url,
            subprotocols=["iacp-auth", valid],
            expect_subprotocol="iacp-auth",
        )
    )

    if include_isolation:
        own, other = await _ensure_task(user.id)
        cases.append(
            await _isolation_case(
                url,
                _headers(valid, origin=origin),
                own,
                other,
            )
        )
    if include_limit:
        cases.append(
            await _limit_case(
                url,
                _headers(valid, origin=origin),
                user.id,
                timeout=timeout,
            )
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url,
        "username": username,
        "cases": cases,
        "ok": all(c["pass"] for c in cases),
        "failed": [c["case"] for c in cases if not c["pass"]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="WebSocket 网络层握手攻击探测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="demo_user")
    parser.add_argument("--isolation", action="store_true", help="加测跨用户事件隔离")
    parser.add_argument("--limit", action="store_true", help="加测单账号连接数上限")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    evidence = asyncio.run(
        run(
            args.base_url,
            username=args.username,
            include_isolation=args.isolation,
            include_limit=args.limit,
            timeout=args.timeout,
        )
    )
    text = json.dumps(evidence, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
