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
from loguru import logger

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


def _heartbeat_once(
    agent_id: str,
    url: str,
    token: str,
    managed: bool,
    keepalive_misses: int,
    on_rejected=None,
) -> tuple[bool, int]:
    """心跳循环的单次迭代。

    返回 (是否应退出, 更新后的 keepalive 失主计数)。独立成函数是为了让
    keepalive 判定可以被逐步驱动测试，不必真的等 interval 秒。
    """
    headers = {"X-Agent-Token": token}
    try:
        body: dict = {"runtime_version": "1.0.0"}
        if managed:
            body["managed"] = True
        resp = httpx.post(url, headers=headers, json=body, timeout=10)
        if resp.status_code in (401, 403, 404):
            if on_rejected is not None:
                try:
                    on_rejected()
                except Exception as exc:  # noqa: BLE001 - 退出回调不能拖住线程
                    log_swallowed(
                        __name__, "managed_agent_shutdown", exc, level="warning"
                    )
            return True, keepalive_misses
        if managed and resp.status_code == 200:
            try:
                data = resp.json()
            except Exception:  # noqa: BLE001 - 响应体异常按 fail-open 处理
                data = {}
            if data.get("keepalive") is False:
                keepalive_misses += 1
                if keepalive_misses >= 3:
                    logger.warning(
                        f"[ManagedAgent] 属主注册表条目已消失（连续 "
                        f"{keepalive_misses} 次心跳被判定失主），自行退出"
                    )
                    if on_rejected is not None:
                        try:
                            on_rejected()
                        except Exception as exc:  # noqa: BLE001
                            log_swallowed(
                                __name__, "managed_agent_shutdown", exc,
                                level="warning",
                            )
                    return True, keepalive_misses
            else:
                keepalive_misses = 0
    except Exception as exc:  # noqa: BLE001 - 网络异常需继续重试
        log_swallowed(__name__, "managed_agent_heartbeat", exc, level="debug")
    return False, keepalive_misses


def _heartbeat_loop(
    agent_id: str,
    platform_url: str,
    token: str,
    interval: int,
    on_rejected=None,
) -> None:
    """向平台上报心跳，直到令牌失效（403/401/404）或被判失主才退出。

    网络抖动不能终止心跳线程，否则平台会把进程判定为离线；失败后按固定
    interval 重试。令牌失效/Agent 被删除说明进程已不该继续服务，回调让
    主线程关闭 uvicorn，避免留下占端口的孤儿进程。

    keepalive 判定（多 worker 部署）：托管进程在请求体里带 ``managed: true``，
    平台在属主 worker 的注册表条目消失时返回 ``keepalive: false``——属主
    崩溃后没有任何进程能回收这个子进程，只能靠它自退。连续多次 False 才
    退出：注册表 TTL（90s）≫ 心跳间隔，单次抖动不该杀进程；平台侧 Redis
    故障时心跳响应不带 keepalive 字段，fail-open 继续运行。
    """
    url = f"{platform_url.rstrip('/')}/agents/{agent_id}/heartbeat"
    managed = os.environ.get("MANAGED_KEEPALIVE") == "1"
    keepalive_misses = 0
    while True:
        should_exit, keepalive_misses = _heartbeat_once(
            agent_id, url, token, managed, keepalive_misses, on_rejected
        )
        if should_exit:
            return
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
