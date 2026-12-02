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
    "provider": "deepseek"          # 模型提供商
  }
]

环境变量:
    PLATFORM_URL  - 后端平台地址 (默认 http://localhost:8000/api/v1)
"""
import subprocess
import sys
import os
import time
import json

ROOT = os.path.dirname(os.path.abspath(__file__))
AGENTS_CONFIG_FILE = os.path.join(ROOT, "agents.json")
BACKEND_ENV_FILE = os.path.join(ROOT, "backend", ".env")
PLATFORM_URL = os.environ.get("PLATFORM_URL", "http://localhost:8000/api/v1")

# 模型配置在 backend/.env 中的键名后缀（如 DEEPSEEK_API_KEY）
_MODEL_ENV_SUFFIXES = ("API_KEY", "MODEL", "BASE_URL", "API_FORMAT")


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
        })
    return validated


def main():
    agents = load_agents()
    if not agents:
        print("[FATAL] 没有可启动的 Agent，请检查 agents.json 配置")
        sys.exit(1)

    # ── 启动前模型配置预检 ────────────────────────────────────────
    # provider 为空且进程环境也没有 LLM_PROVIDER 的 Agent，注册后一调用
    # /task 就会 RuntimeError，整条链路没有模型。全部缺失时直接拒绝启动，
    # 并给出修复步骤，而不是等运行时才报错。
    env_provider = (os.environ.get("LLM_PROVIDER") or "").strip()
    unconfigured = [
        a["name"]
        for a in agents
        if not (a.get("provider") or env_provider)
    ]
    if unconfigured:
        if len(unconfigured) == len(agents):
            print("[FATAL] 所有 Agent 均未配置模型，整条链路无法调用 LLM，拒绝启动。")
            print("  修复方式（二选一）：")
            print("    1. 在 agents.json 中给每个 Agent 填 provider（如 deepseek/anthropic），")
            print("       并在 backend/.env 加对应 <PROVIDER>_API_KEY 与 <PROVIDER>_MODEL")
            print("    2. 或设置进程环境变量 LLM_PROVIDER 及对应模型配置后重新运行")
            sys.exit(1)
        print(
            f"[ERROR] 以下 Agent 未配置模型，启动后调用 /task 会失败: "
            f"{', '.join(unconfigured)}"
        )

    print(f"=== IACP Agent Launcher ===")
    print(f"  平台地址: {PLATFORM_URL}")
    print(f"  配置来源: {AGENTS_CONFIG_FILE}\n")

    processes = []
    for agent in agents:
        agent_path = os.path.join(ROOT, agent["script"])
        name = agent["name"]

        print(f"[START] {name} (type={agent['type']}, port={agent['port']})...")

        env = os.environ.copy()
        env.setdefault("PLATFORM_URL", PLATFORM_URL)
        env["AGENT_NAME"] = name
        env["AGENT_TYPE"] = agent["type"]
        env["AGENT_PORT"] = agent["port"]
        # 与后端 .env 中的 AGENT_TOKEN 保持一致时，Agent /task 接口会校验该令牌
        agent_token = os.environ.get("AGENT_API_TOKEN") or _read_env_value(
            os.path.join(ROOT, "backend", ".env"), "AGENT_TOKEN"
        )
        if agent_token:
            env["AGENT_API_TOKEN"] = agent_token

        # 单独配置任务令牌时，后端向 Agent /task 发送该令牌。
        # 必须显式注入，否则 Agent 只接受 AGENT_API_TOKEN 而返回 401。
        agent_task_token = os.environ.get("AGENT_TASK_TOKEN") or _read_env_value(
            BACKEND_ENV_FILE, "AGENT_TASK_TOKEN"
        )
        if agent_task_token:
            env["AGENT_TASK_TOKEN"] = agent_task_token

        # 按 agents.json 的 provider 从 backend/.env 注入模型配置，
        # 避免 Agent /task 因缺少 LLM_PROVIDER 直接报错后再触发自愈重试
        provider = agent.get("provider") or os.environ.get("LLM_PROVIDER", "")
        if provider:
            prefix = provider.upper()
            model_env = _provider_model_env(provider)
            if model_env.get(f"{prefix}_API_KEY") and model_env.get(f"{prefix}_MODEL"):
                env["LLM_PROVIDER"] = provider
                env.update(model_env)
                print(f"        模型: {provider} / {model_env[f'{prefix}_MODEL']} (来自 backend/.env)")
            else:
                print(
                    f"[WARN] {name}: backend/.env 缺少 {prefix}_API_KEY / {prefix}_MODEL，"
                    f"请通过进程环境变量补齐模型配置；启动器不会读取 Agent 本地 .env"
                )
        else:
            print(
                f"[WARN] {name}: 未配置 provider，请通过进程环境变量设置 "
                f"LLM_PROVIDER 及对应模型配置；启动器不会读取 Agent 本地 .env"
            )

        # 交给子进程直接继承控制台输出，避免 PIPE 缓冲区写满导致子进程阻塞
        proc = subprocess.Popen(
            [sys.executable, agent_path],
            cwd=ROOT,
            env=env,
            stdout=None,
            stderr=None,
            text=True,
        )
        processes.append((name, proc))
        time.sleep(1)

    print(f"\n已启动 {len(processes)} 个 Agent\n")
    print("Agent 列表:")
    for agent in agents:
        ep = os.environ.get("AGENT_ENDPOINT", "")
        base = ep if ep else f"http://localhost:{agent['port']}"
        print(f"  {agent['name']:24s} -> {base}  ({agent['type']})")
    print("\n按 Ctrl+C 停止所有 Agent...\n")

    def stop_all():
        """可靠地停止所有子进程，避免留下孤儿进程。"""
        for name, proc in processes:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        # 给子进程一点时间正常退出，超时再强制 kill
        deadline = time.time() + 5
        for name, proc in processes:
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
        # 旧实现的 for proc.wait() 只盯着第一个进程：第一个退出后其它进程
        # 可能已崩溃或成孤儿却无人察觉。改为轮询全部进程，任一退出立即报告。
        while True:
            alive = [(n, p) for n, p in processes if p.poll() is None]
            if not alive:
                print("\n所有 Agent 进程均已退出。")
                break
            for name, proc in processes:
                rc = proc.poll()
                if rc is not None and not getattr(proc, "_reported", False):
                    proc._reported = True  # type: ignore[attr-defined]
                    level = "INFO" if rc == 0 else "ERROR"
                    print(f"[{level}] Agent {name} 已退出，退出码={rc}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在停止所有 Agent...")
    finally:
        # 无论正常退出、异常还是 Ctrl+C，都清理所有子进程，杜绝孤儿
        stop_all()
        print("所有 Agent 已停止。")


if __name__ == "__main__":
    main()
