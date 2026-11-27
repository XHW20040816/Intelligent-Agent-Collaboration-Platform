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
                    f"Agent 执行将依赖其本地 .env 中的 LLM_PROVIDER 配置"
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

    try:
        for name, proc in processes:
            proc.wait()
    except KeyboardInterrupt:
        print("\n正在停止所有 Agent...")
        for name, proc in processes:
            proc.terminate()
        for name, proc in processes:
            proc.wait()
        print("所有 Agent 已停止。")


if __name__ == "__main__":
    main()
