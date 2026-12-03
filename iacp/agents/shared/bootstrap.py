"""智能体统一启动引导。

各 Agent 的 main.py 只需要声明自身类型、端口、能力与描述，注册、专属令牌、
心跳和 HTTP 服务都由这里统一处理，避免五份复制粘贴的启动代码。
"""
import asyncio
import os
import sys
from dataclasses import dataclass

import httpx

from shared.agent_server import agent_auth_headers, run_agent_server, set_self_token


@dataclass(frozen=True)
class AgentSpec:
    agent_type: str
    agent_name: str
    port: int
    capabilities: list[dict]
    description: str


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


async def _register(platform_url: str, payload: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{platform_url}/agents", json=payload, headers=agent_auth_headers()
        )
        resp.raise_for_status()
        data = resp.json()

    # 后端会为新注册的 Agent 下发专属令牌，后续心跳与 /task 校验都用它
    token = (data.get("agent_token") or "").strip()
    if token:
        set_self_token(token)
        print(f"[{payload['name']}] 已获取专属令牌，后续请求将使用独立鉴权")
    return data


async def _heartbeat_loop(platform_url: str, agent_id: str, interval: int) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        consecutive_failures = 0
        while True:
            try:
                # 心跳携带运行期版本，供调度器做版本协商过滤
                resp = await client.post(
                    f"{platform_url}/agents/{agent_id}/heartbeat",
                    headers=agent_auth_headers(),
                    json={"runtime_version": _env("AGENT_RUNTIME_VERSION", "1.0.0")},
                )
                # 旧实现忽略 HTTP 状态：401/404/500 都被当成心跳成功，
                # 后端会以"超时"误判 Agent 离线，而 Agent 自己毫无察觉。
                if resp.status_code >= 400:
                    consecutive_failures += 1
                    print(
                        f"[heartbeat] {agent_id}: HTTP {resp.status_code} "
                        f"(连续失败 {consecutive_failures} 次)"
                    )
                else:
                    consecutive_failures = 0
            except Exception as e:
                consecutive_failures += 1
                print(f"[heartbeat] {agent_id}: {e}")
            await asyncio.sleep(interval)


async def _run(spec: AgentSpec) -> None:
    platform_url = _env("PLATFORM_URL", "http://localhost:8000/api/v1").rstrip("/")
    agent_name = _env("AGENT_NAME", spec.agent_name)
    agent_type = _env("AGENT_TYPE", spec.agent_type)
    port = int(_env("AGENT_PORT", str(spec.port)))
    endpoint = _env("AGENT_ENDPOINT", f"http://localhost:{port}")
    interval = int(_env("IACP_HEARTBEAT_INTERVAL", "30"))

    print(f"[{agent_name}] Starting on port {port}...")
    asyncio.create_task(
        asyncio.to_thread(run_agent_server, agent_type, agent_name, port)
    )
    await asyncio.sleep(1.5)

    agent = await _register(
        platform_url,
        {
            "name": agent_name,
            "type": agent_type,
            "model": "",
            "api_format": "openai_chat",
            "api_key": "",
            "capabilities": spec.capabilities,
            "description": spec.description,
            "endpoint": endpoint,
        },
    )
    print(f"Registered: {agent['name']} ({agent['id']})")
    await _heartbeat_loop(platform_url, agent["id"], interval)


def run_agent(spec: AgentSpec) -> None:
    """启动 Agent：后台 HTTP 服务 + 注册 + 心跳。"""
    try:
        asyncio.run(_run(spec))
    except httpx.HTTPStatusError as e:
        print(
            f"[{spec.agent_name}] 注册失败: {e.response.status_code} {e.response.text}",
            file=sys.stderr,
        )
        sys.exit(1)
    except KeyboardInterrupt:
        pass
