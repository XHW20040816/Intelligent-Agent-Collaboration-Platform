"""托管 Agent 进程入口。

由 ``app/services/agent_runtime.py`` 以子进程方式拉起，复用
``agents/shared/agent_server.py`` 的统一 HTTP 服务，避免为「我的智能体」
复制一套任务处理逻辑。模型配置通过 ``MANAGED_*`` 环境变量注入后，这里把
``LLM_PROVIDER`` 指向 ``managed``，agent_server 会按
``MANAGED_API_KEY / MANAGED_MODEL / MANAGED_BASE_URL / MANAGED_API_FORMAT``
读取，密钥不落盘。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn

# agents/ 与 backend/ 平级：托管进程以 backend 为 cwd 启动，但脚本方式运行时
# sys.path[0] 是脚本所在目录（app/workers），必须显式补齐 backend 与 agents，
# 否则 `import app.core...` 直接 ModuleNotFoundError。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_AGENTS_DIR = Path(__file__).resolve().parents[3] / "agents"
for _path in (_AGENTS_DIR, _BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from shared.agent_server import create_agent_app, set_self_token  # noqa: E402

from app.core.observability import log_swallowed  # noqa: E402

_TYPE_ALIASES = {
    "plan": "plan_agent",
    "code": "code_agent",
    "test": "test_agent",
    "review": "review_agent",
    "doc": "doc_agent",
}


def _normalize_type(raw: str) -> str:
    """把前端保存的类型简写（code/test/...）翻译成 agent_server 的类型。"""
    value = (raw or "").strip().lower()
    return _TYPE_ALIASES.get(value, value or "code_agent")


def _apply_model_env() -> None:
    """把托管注入的模型配置接到 agent_server 的通用约定上。

    agent_server 读取 ``LLM_PROVIDER`` 后再按 ``{PROVIDER}_*`` 取密钥与模型；
    托管统一用 ``managed`` 作为 provider，具体值仍放在 ``MANAGED_*`` 里。
    """
    provider = (os.environ.get("MANAGED_LLM_PROVIDER") or "").strip()
    if provider:
        os.environ["LLM_PROVIDER"] = provider


def _heartbeat_loop(
    agent_id: str,
    platform_url: str,
    token: str,
    interval: int,
    on_rejected=None,
) -> None:
    """向平台上报心跳，直到令牌失效（403/401/404）才退出。

    网络抖动不能终止心跳线程，否则平台会把进程判定为离线；失败后按固定
    interval 重试。令牌失效/Agent 被删除说明进程已不该继续服务，回调让
    主线程关闭 uvicorn，避免留下占端口的孤儿进程。
    """
    url = f"{platform_url.rstrip('/')}/agents/{agent_id}/heartbeat"
    headers = {"X-Agent-Token": token}
    while True:
        try:
            resp = httpx.post(
                url,
                headers=headers,
                json={"runtime_version": "1.0.0"},
                timeout=10,
            )
            if resp.status_code in (401, 403, 404):
                if on_rejected is not None:
                    try:
                        on_rejected()
                    except Exception as exc:  # noqa: BLE001 - 退出回调不能拖住线程
                        log_swallowed(
                            __name__, "managed_agent_shutdown", exc, level="warning"
                        )
                return
        except Exception as exc:  # noqa: BLE001 - 网络异常需继续重试
            log_swallowed(__name__, "managed_agent_heartbeat", exc, level="debug")
        time.sleep(max(1, interval))


def main() -> None:
    agent_id = (os.environ.get("AGENT_ID") or "").strip()
    token = (os.environ.get("AGENT_RUNTIME_TOKEN") or "").strip()
    if not agent_id or not token:
        print(
            "[managed-agent] 缺少 AGENT_ID / AGENT_RUNTIME_TOKEN，拒绝启动",
            file=sys.stderr,
        )
        raise SystemExit(2)

    set_self_token(token)
    _apply_model_env()

    agent_type = _normalize_type(os.environ.get("AGENT_TYPE", ""))
    name = (os.environ.get("AGENT_NAME") or agent_id).strip()
    host = (os.environ.get("AGENT_HOST") or "127.0.0.1").strip()
    port = int(os.environ.get("AGENT_PORT") or "8000")
    platform_url = (
        os.environ.get("PLATFORM_URL") or "http://127.0.0.1:8000/api/v1"
    ).strip()
    interval = max(5, int(os.environ.get("IACP_HEARTBEAT_INTERVAL") or "30"))

    server = uvicorn.Server(
        uvicorn.Config(create_agent_app(agent_type, name), host=host, port=port)
    )

    def _stop_server() -> None:
        # 令牌被拒/Agent 已删除：优雅退出 uvicorn 主循环，释放端口
        server.should_exit = True

    threading.Thread(
        target=_heartbeat_loop,
        args=(agent_id, platform_url, token, interval, _stop_server),
        name="managed-agent-heartbeat",
        daemon=True,
    ).start()

    server.run()


if __name__ == "__main__":  # pragma: no cover - 独立进程入口
    main()
