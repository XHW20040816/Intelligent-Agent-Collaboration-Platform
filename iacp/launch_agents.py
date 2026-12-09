"""
一键启动 Agent 服务器。

所有 Agent 由用户通过 agents.json 配置文件定义，不做硬编码。

配置文件 (agents.json):
[
  {
    "name": "CodeAgent-01",        # Agent 显示名称
    "type": "code_agent",           # 智能体类型
    "script": "agents/code_agent/main.py",  # 启动脚本路径 (相对于项目根目录)
    "port": 8001,                   # 监听端口
    "provider": "deepseek",         # 模型提供商（可选，模型由平台代理时留空）
    "endpoint": "http://agents:8001"  # 可选：显式注册端点
  }
]

环境变量:
    AGENTS_CONFIG       - Agent 清单文件名（相对项目根目录，默认 agents.json）
    PLATFORM_URL        - 后端平台地址 (默认 http://localhost:8000/api/v1)
    AGENT_HOST          - Agent HTTP 监听地址（容器内应设 0.0.0.0）
    AGENT_ENDPOINT_BASE - 注册端点前缀，按端口生成 {base}:{port}，
                          例如容器部署设为 http://agents
    AGENT_ENDPOINT      - 旧版全局端点覆盖；多 Agent 时请用 {port} 占位
"""
import subprocess
import sys
import os
import time
import json

ROOT = os.path.dirname(os.path.abspath(__file__))
# 默认读 agents.json；对照实验等场景可用环境变量 AGENTS_CONFIG 换成另一份清单
# （如 agents.experiment.json），不改动默认拓扑
AGENTS_CONFIG_FILE = os.path.join(ROOT, os.environ.get("AGENTS_CONFIG", "agents.json"))
BACKEND_ENV_FILE = os.path.join(ROOT, "backend", ".env")
PLATFORM_URL = os.environ.get("PLATFORM_URL", "http://localhost:8000/api/v1")

# 模型配置在 backend/.env 中的键名后缀（如 DEEPSEEK_API_KEY）
_MODEL_ENV_SUFFIXES = ("API_KEY", "MODEL", "BASE_URL", "API_FORMAT")

# 子进程崩溃后的重启退避（秒）：1,2,4,8,16,30 封顶
_MAX_RESTART_DELAY = 30
_HEALTHY_RESET_SECONDS = 60


def _read_env_value(path: str, key: str) -> str:
    """从后端 .env 读取配置（launch_agents 不依赖 pydantic-settings）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _provider_model_env(provider: str) -> dict[str, str]:
    """读取 backend/.env 中 {PROVIDER}_API_KEY / _MODEL / _BASE_URL / _API_FORMAT。"""
    prefix = provider.upper()
    values: dict[str, str] = {}
    for suffix in _MODEL_ENV_SUFFIXES:
        value = _read_env_value(BACKEND_ENV_FILE, f"{prefix}_{suffix}")
        if value:
            values[f"{prefix}_{suffix}"] = value
    return values


def load_agents() -> list[dict]:
    """从 agents.json 加载 Agent 配置。"""
    if not os.path.exists(AGENTS_CONFIG_FILE):
        print(f"[ERROR] 配置文件不存在: {AGENTS_CONFIG_FILE}")
        sys.exit(1)

    with open(AGENTS_CONFIG_FILE, "r", encoding="utf-8") as f:
        agents = json.load(f)

    validated = []
    for i, agent in enumerate(agents):
        name = agent.get("name", "")
        atype = agent.get("type", "")
        script = agent.get("script", "")
        port = agent.get("port", 0)

        if not name or not atype or not script:
            print(f"[WARN] agents.json[{i}] 缺少 name/type/script，已跳过")
            continue

        if not os.path.exists(os.path.join(ROOT, script)):
            print(f"[WARN] {name}: 脚本不存在 ({script})，已跳过")
            continue

        validated.append({
            "name": name,
            "type": atype,
            "script": script,
            "port": str(port),
            "provider": (agent.get("provider") or "").strip(),
            "endpoint": (agent.get("endpoint") or "").strip(),
        })
    return validated


def _agent_endpoint(agent: dict) -> str:
    """计算该 Agent 注册到平台的端点。

    优先级：agents.json 显式 endpoint > AGENT_ENDPOINT_BASE + 端口 >
    旧版 AGENT_ENDPOINT（支持 {port} 占位）> localhost + 端口。
    容器部署时 base 用服务名（如 http://agents），避免后端把 localhost
    解析成自己。
    """
    explicit = (agent.get("endpoint") or "").strip()
    if explicit:
        return explicit
    base = (os.environ.get("AGENT_ENDPOINT_BASE") or "").strip()
    if base:
        return f"{base.rstrip('/')}:{agent['port']}"
    override = (os.environ.get("AGENT_ENDPOINT") or "").strip()
    if override:
        return override.replace("{port}", str(agent["port"]))
    return f"http://localhost:{agent['port']}"


def _build_child_env(agent: dict) -> dict:
    """构造单个 Agent 子进程环境（每个子进程端点不同）。"""
    name = agent["name"]
    env = os.environ.copy()
    env.setdefault("PLATFORM_URL", PLATFORM_URL)
    env["AGENT_NAME"] = name
    env["AGENT_TYPE"] = agent["type"]
    env["AGENT_PORT"] = agent["port"]
    env["AGENT_ENDPOINT"] = _agent_endpoint(agent)

    # 专属令牌落盘目录：重启后 Agent 优先用自己的令牌注册/心跳。
    state_dir = env.get(
        "AGENT_STATE_DIR", os.path.join(os.path.expanduser("~"), ".iacp_agents")
    )
    env.setdefault("AGENT_STATE_DIR", state_dir)

    # 共享令牌只用于“首次注册”和“平台侧记录丢失后的重新注册”；
    # Agent 的 /task 与 /cancel 已不再接受它（见 agent_server._check_task_auth），
    # 因此即使泄露也无法横向驱动其他 Agent。
    agent_token = (
        os.environ.get("AGENT_API_TOKEN")
        or os.environ.get("AGENT_TOKEN")
        or _read_env_value(BACKEND_ENV_FILE, "AGENT_TOKEN")
    )
    if agent_token:
        env["AGENT_API_TOKEN"] = agent_token

    # 单独配置任务令牌时，后端向 Agent /task 发送该令牌。
    agent_task_token = os.environ.get("AGENT_TASK_TOKEN") or _read_env_value(
        BACKEND_ENV_FILE, "AGENT_TASK_TOKEN"
    )
    if agent_task_token:
        env["AGENT_TASK_TOKEN"] = agent_task_token

    # Pro 扩展开关从 backend/.env 透传给 Agent 子进程
    for pro_flag in ("PRO_AUTOGEN_ENABLED", "PRO_CREWAI_ENABLED"):
        value = os.environ.get(pro_flag) or _read_env_value(BACKEND_ENV_FILE, pro_flag)
        if value:
            env[pro_flag] = value

    # 按 agents.json 的 provider 从 backend/.env 注入模型配置；
    # 模型由平台代理时 provider 为空，无需本地凭据。
    provider = agent.get("provider") or os.environ.get("LLM_PROVIDER", "")
    if provider:
        prefix = provider.upper()
        model_env = _provider_model_env(provider)
        if model_env.get(f"{prefix}_API_KEY") and model_env.get(f"{prefix}_MODEL"):
            env["LLM_PROVIDER"] = provider
            env.update(model_env)
        else:
            print(
                f"[WARN] {name}: backend/.env 缺少 {prefix}_API_KEY / {prefix}_MODEL，"
                f"请通过进程环境变量补齐模型配置；启动器不会读取 Agent 本地 .env"
            )
    return env


def _spawn(agent: dict) -> subprocess.Popen:
    """拉起一个 Agent 子进程。"""
    agent_path = os.path.join(ROOT, agent["script"])
    proc = subprocess.Popen(
        [sys.executable, agent_path],
        cwd=ROOT,
        env=_build_child_env(agent),
        stdout=None,
        stderr=None,
        text=True,
    )
    proc._started_at = time.time()  # type: ignore[attr-defined]
    return proc


def main():
    agents = load_agents()
    if not agents:
        print("[FATAL] 没有可启动的 Agent，请检查 agents.json 配置")
        sys.exit(1)

    # 启动前模型配置预检：模型凭据由用户在前端注册，后端通过 LLM 代理下发
    # 调用权；Agent 本地 provider 为空不再阻断启动。
    env_provider = (os.environ.get("LLM_PROVIDER") or "").strip()
    unconfigured = [
        a["name"] for a in agents if not (a.get("provider") or env_provider)
    ]
    if unconfigured:
        print(
            f"[WARN] 以下 Agent 未配置本地 provider（将使用平台 LLM 代理）: "
            f"{', '.join(unconfigured)}"
        )

    if len(agents) > 1 and (os.environ.get("AGENT_ENDPOINT") or "").strip():
        if "{port}" not in os.environ["AGENT_ENDPOINT"]:
            print(
                "[WARN] 检测到全局 AGENT_ENDPOINT 且存在多个 Agent：所有实例会注册同一端点。"
                "请改用 AGENT_ENDPOINT_BASE 或在 AGENT_ENDPOINT 中使用 {port} 占位。"
            )

    print("=== IACP Agent Launcher ===")
    print(f"  平台地址: {PLATFORM_URL}")
    print(f"  配置来源: {AGENTS_CONFIG_FILE}")
    print(f"  监听地址: {os.environ.get('AGENT_HOST', '127.0.0.1')}\n")

    agents_by_name = {a["name"]: a for a in agents}
    processes: dict[str, subprocess.Popen | None] = {}
    restarts: dict[str, dict] = {}

    for agent in agents:
        processes[agent["name"]] = _spawn(agent)
        time.sleep(0.6)

    print(f"\n已启动 {len(processes)} 个 Agent\n")
    print("Agent 列表:")
    for agent in agents:
        print(
            f"  {agent['name']:24s} -> {_agent_endpoint(agent)}"
            f"  ({agent['type']})"
        )
    print("\n按 Ctrl+C 停止所有 Agent...\n")

    def stop_all():
        """可靠地停止所有子进程，避免留下孤儿进程。"""
        for proc in processes.values():
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.time() + 5
        for proc in processes.values():
            if proc is None:
                continue
            remaining = max(0, deadline - time.time())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except OSError:
                    pass

    try:
        while True:
            now = time.time()
            for name, proc in processes.items():
                if proc is None:
                    continue
                rc = proc.poll()
                if rc is None:
                    # 稳定运行一段时间后清零退避，避免偶发失败导致一直慢重启
                    info = restarts.setdefault(name, {"count": 0, "next": 0.0})
                    started = getattr(proc, "_started_at", now)
                    if info["count"] and now - started >= _HEALTHY_RESET_SECONDS:
                        info["count"] = 0
                    continue

                info = restarts.setdefault(name, {"count": 0, "next": 0.0})
                delay = min(_MAX_RESTART_DELAY, 2 ** min(info["count"], 5))
                info["next"] = now + delay
                info["count"] += 1
                level = "INFO" if rc == 0 else "ERROR"
                print(
                    f"[{level}] Agent {name} 已退出，退出码={rc}；"
                    f"{delay}s 后重启（第 {info['count']} 次）"
                )
                processes[name] = None

            for name, proc in processes.items():
                if proc is not None:
                    continue
                info = restarts[name]
                if now < info["next"]:
                    continue
                print(f"[RESTART] 重新拉起 {name} ...")
                try:
                    processes[name] = _spawn(agents_by_name[name])
                except Exception as exc:  # noqa: BLE001 - 启动失败继续退避
                    delay = min(_MAX_RESTART_DELAY, 2 ** min(info["count"], 5))
                    info["next"] = time.time() + delay
                    info["count"] += 1
                    print(f"[ERROR] 重启 {name} 失败: {exc}；{delay}s 后重试")

            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在停止所有 Agent...")
    finally:
        # 无论正常退出、异常还是 Ctrl+C，都清理所有子进程，杜绝孤儿
        stop_all()
        print("所有 Agent 已停止。")


if __name__ == "__main__":
    main()
