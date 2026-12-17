"""智能体统一启动引导。

各 Agent 的 main.py 只需要声明自身类型、端口、能力与描述，注册、专属令牌、
心跳和 HTTP 服务都由这里统一处理，避免五份复制粘贴的启动代码。
"""
import asyncio
import os
from dataclasses import dataclass

import httpx
from shared.agent_server import agent_auth_headers, run_agent_server, set_self_token

# HTTP 服务线程的任务必须保留强引用：事件循环只弱引用任务，不保存会被 GC，
# 线上表现为 "Task was destroyed but it is pending" 且异常无人接管。
_BACKGROUND_TASKS: set = set()


def _on_server_task_done(task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        print(f"[server] 后台 HTTP 服务异常退出: {exc!r}")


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


def _token_file(agent_name: str) -> str:
    """专属令牌的本地持久化路径（容器内需把 AGENT_STATE_DIR 挂成持久卷）。"""
    state_dir = _env(
        "AGENT_STATE_DIR", os.path.join(os.path.expanduser("~"), ".iacp_agents")
    )
    safe = "".join(ch for ch in agent_name if ch.isalnum() or ch in "-_") or "agent"
    return os.path.join(state_dir, f"{safe}.token")


def _read_saved_token(agent_name: str) -> str:
    try:
        with open(_token_file(agent_name), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _save_token(agent_name: str, token: str) -> None:
    path = _token_file(agent_name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
    except OSError as exc:
        print(f"[{agent_name}] 专属令牌落盘失败（重启后需重新注册）: {exc}")


async def _register(platform_url: str, payload: dict) -> dict:
    agent_name = str(payload.get("name") or "")
    saved = _read_saved_token(agent_name)
    if saved:
        # 重启后优先用上次下发的专属令牌，不再依赖环境里的共享 AGENT_TOKEN
        set_self_token(saved)

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{platform_url}/agents", json=payload, headers=agent_auth_headers()
        )
        if resp.status_code in (401, 404) and saved:
            # 平台已删除该 Agent 或轮换了令牌：回退共享令牌重新注册一次
            set_self_token("")
            resp = await client.post(
                f"{platform_url}/agents", json=payload, headers=agent_auth_headers()
            )
        resp.raise_for_status()
        data = resp.json()

    # 后端会为新注册的 Agent 下发专属令牌，后续心跳与 /task 校验都用它
    token = (data.get("agent_token") or "").strip()
    if token:
        set_self_token(token)
        _save_token(agent_name, token)
        print(f"[{payload['name']}] 已获取专属令牌，后续请求将使用独立鉴权")
    return data


async def _heartbeat_loop(
    platform_url: str,
    payload: dict,
    agent_id: str,
    interval: int,
) -> None:
    """持续心跳；平台重建库/令牌失效时自动重新注册。

    失败按指数退避（最长 5 分钟），连续 401/403/404 视为 Agent 已在平台
    侧失效，立即重新走注册流程并刷新专属令牌。
    """
    consecutive_failures = 0
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            try:
                # 心跳携带运行期版本，供调度器做版本协商过滤
                resp = await client.post(
                    f"{platform_url}/agents/{agent_id}/heartbeat",
                    headers=agent_auth_headers(),
                    json={"runtime_version": _env("AGENT_RUNTIME_VERSION", "1.0.0")},
                )
                if resp.status_code in (401, 403, 404):
                    print(
                        f"[heartbeat] {payload.get('name')}: HTTP {resp.status_code}，"
                        f"重新注册以恢复平台侧记录"
                    )
                    try:
                        data = await _register(platform_url, payload)
                        agent_id = str(data.get("id") or agent_id)
                        consecutive_failures = 0
                        print(f"[heartbeat] 已重新注册，agent_id={agent_id}")
                    except Exception as exc:  # noqa: BLE001
                        consecutive_failures += 1
                        print(f"[heartbeat] 重新注册失败: {exc}")
                elif resp.status_code >= 400:
                    consecutive_failures += 1
                    print(
                        f"[heartbeat] {agent_id}: HTTP {resp.status_code} "
                        f"(连续失败 {consecutive_failures} 次)"
                    )
                else:
                    if consecutive_failures:
                        print("[heartbeat] 已恢复")
                    consecutive_failures = 0
            except Exception as e:  # noqa: BLE001 - 网络异常需要退避重试
                consecutive_failures += 1
                print(f"[heartbeat] {agent_id}: {e}")

            if consecutive_failures:
                delay = min(300, interval * (2 ** min(consecutive_failures - 1, 4)))
            else:
                delay = interval
            await asyncio.sleep(delay)


async def _register_until_ready(
    platform_url: str, payload: dict, agent_name: str
) -> dict:
    """注册直到成功（指数退避，封顶 30s）。

    注册必须重试而不是让进程退出：Agent 的 HTTP 服务在注册之前就已经起来，
    注册失败时若让主协程抛出，asyncio.run 会等后台服务线程（to_thread）跑到
    300s 超时才收尾——进程既不死也不再注册，平台侧 last_heartbeat 永久停住，
    随后被判 paused，前端看起来"五个 Agent 全掉线"。后端重启/网络抖动都会
    走到这条路径，所以这里无限重试，直到拿到 agent 记录。
    """
    delay = 2
    attempt = 0
    while True:
        try:
            data = await _register(platform_url, payload)
            print(f"[register] {agent_name} 注册成功: {data.get('id')}")
            return data
        except Exception as exc:  # noqa: BLE001 - 网络与 HTTP 错误都按退避重试
            attempt += 1
            print(
                f"[register] {agent_name} 注册失败（第 {attempt} 次）: {exc}；"
                f"{delay}s 后重试"
            )
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)


async def _run(spec: AgentSpec) -> None:
    platform_url = _env("PLATFORM_URL", "http://localhost:8000/api/v1").rstrip("/")
    agent_name = _env("AGENT_NAME", spec.agent_name)
    agent_type = _env("AGENT_TYPE", spec.agent_type)
    port = int(_env("AGENT_PORT", str(spec.port)))
    endpoint = _env("AGENT_ENDPOINT", f"http://localhost:{port}")
    interval = int(_env("IACP_HEARTBEAT_INTERVAL", "30"))

    print(f"[{agent_name}] Starting on port {port}...")
    server_task = asyncio.create_task(
        asyncio.to_thread(run_agent_server, agent_type, agent_name, port)
    )
    _BACKGROUND_TASKS.add(server_task)
    server_task.add_done_callback(_on_server_task_done)
    await asyncio.sleep(1.5)

    payload = {
        "name": agent_name,
        "type": agent_type,
        "model": "",
        "api_format": "openai_chat",
        "api_key": "",
        "capabilities": spec.capabilities,
        "description": spec.description,
        "endpoint": endpoint,
    }
    agent = await _register_until_ready(platform_url, payload, agent_name)
    print(f"Registered: {agent['name']} ({agent['id']})")
    await _heartbeat_loop(platform_url, payload, agent["id"], interval)


def run_agent(spec: AgentSpec) -> None:
    """启动 Agent：后台 HTTP 服务 + 注册 + 心跳（注册失败一直重试，不退出）。"""
    try:
        asyncio.run(_run(spec))
    except KeyboardInterrupt:
        pass
