"""用户自建智能体的进程托管。

用户在前端保存的「我的智能体」默认只是模型配置（数据库行，无进程）。
本模块负责把它真正托管成一个独立服务进程：

- ``allocate`` 分配端口与运行期专属令牌；
- ``launch`` 用该 Agent 的模型配置拉起 ``managed_agent_runner`` 子进程；
- 子进程监听 HTTP 并由 ``/task`` 参与调度，同时向平台心跳；
- ``stop`` / ``shutdown`` 负责回收，避免留下孤儿进程。

约束：托管进程与后端必须同机（或同 Pod 网络命名空间），因为端点默认是
``127.0.0.1``。多 worker 部署下进程句柄只属于拉起它的 worker，跨 worker
的状态查询 / 停止 / 配额由 ``agent_runtime_registry``（Redis 控制面）路由。
"""
from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from app.config import settings
from app.core.observability import log_swallowed

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_RUNNER = Path(__file__).resolve().parents[1] / "workers" / "managed_agent_runner.py"

_TERMINATE_GRACE_SECONDS = 5.0
# 启动自检窗口：子进程若因端口被抢/依赖缺失秒退，必须在这段窗口内发现。
# 太短会把"还在 import 慢依赖"误判成失败，太长会拖慢启动接口。
_STARTUP_PROBE_SECONDS = 1.5
_STARTUP_PROBE_INTERVAL = 0.1
# 端口在 allocate 与子进程 bind 之间存在空隙（必须先 close 才能让子进程
# 复用），被抢占时换端口重试，而不是把"系统繁忙"报成用户的配置错误。
_LAUNCH_ATTEMPTS = 3


class _EarlyExit(RuntimeError):
    """托管子进程启动后立即退出（可换端口重试的失败）。"""

# 子进程只继承运行必需的宿主环境（PATH/临时目录/代理/证书），绝不整份复制：
# os.environ 里还有 JWT_SECRET_KEY、ENCRYPTION_KEY、DATABASE_URL 等平台凭据，
# 托管进程与用户可控的模型配置同处一个进程，不能让它读到平台根密钥。
_ALLOWED_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
    "LANG", "LANGUAGE", "LC_ALL",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONUNBUFFERED",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HF_HOME", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
    "LD_LIBRARY_PATH",
})


def runtime_supported() -> tuple[bool, str]:
    """兼容保留：多 worker 已由 Redis 控制面支持，恒返回可用。

    历史上这里按 ``WEB_CONCURRENCY`` 拒绝多 worker（进程只属拉起者，状态/
    停止不可靠）；引入 ``agent_runtime_registry`` 后跨 worker 的查询与停止
    走 Redis 路由，该限制不再成立。保留函数是为了不惊动依赖它的调用方与
    测试；新代码不要再依赖它做门禁。
    """
    return True, ""


@dataclass(frozen=True)
class RuntimePlan:
    """一次托管启动所需的运行期参数。"""

    port: int
    endpoint: str
    token: str


@dataclass
class _ManagedProcess:
    proc: subprocess.Popen
    log_handle: Any
    plan: RuntimePlan
    started_at: float = field(default_factory=time.time)


def _advertise_host() -> str:
    """落库端点用的主机名：显式配了 advertise 就用它，否则沿用监听地址。"""
    host = (settings.managed_agent_advertise_host or "").strip()
    return host or (settings.managed_agent_host or "127.0.0.1").strip()


def _allocate_port() -> int:
    """从系统申请一个空闲端口（先占用再释放，绑定本机回环地址）。

    刻意不开 SO_REUSEADDR：Linux 上它会把 TIME_WAIT 端口也算成"可用"，
    Windows 上更直接——开了就允许别的进程抢同一端口。分配与子进程 bind
    之间仍有一段空隙（不能把已经 bind 的 socket 交给子进程），所以调用方
    必须容忍启动失败并换端口重试，见 ``launch``。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_early_exit(proc: subprocess.Popen) -> int | None:
    """在启动自检窗口内轮询子进程；窗口内退出则返回退出码，否则返回 None。

    只 sleep 一次固定时长会两头不讨好：太短抓不到 import 慢依赖后的报错，
    太长拖慢启动接口。轮询让"已经退了"立刻返回，"还在跑"最多等满窗口。
    """
    deadline = time.monotonic() + _STARTUP_PROBE_SECONDS
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        if time.monotonic() >= deadline:
            return None
        time.sleep(_STARTUP_PROBE_INTERVAL)


class AgentRuntimeManager:
    """托管用户自建 Agent 子进程的单例管理器。"""

    def __init__(self) -> None:
        self._procs: dict[str, _ManagedProcess] = {}
        # 已分配端口但尚未完成 launch 的占位：并发启动请求会在 await 期间
        # 同时通过「未运行」检查，必须先把 agent_id 占住。
        self._pending: set[str] = set()
        self._lock = threading.RLock()

    # ── 查状态 ────────────────────────────────────────────────────
    def is_running(self, agent_id: str) -> bool:
        with self._lock:
            record = self._procs.get(agent_id)
        return bool(record and record.proc.poll() is None)

    def info(self, agent_id: str) -> dict:
        with self._lock:
            record = self._procs.get(agent_id)
        if record is None:
            return {"running": False}
        exit_code = record.proc.poll()
        return {
            "running": exit_code is None,
            "pid": record.proc.pid,
            "endpoint": record.plan.endpoint,
            "started_at": record.started_at,
            "exit_code": exit_code,
        }

    def running_ids(self) -> list[str]:
        with self._lock:
            return [aid for aid, rec in self._procs.items() if rec.proc.poll() is None]

    # ── 启动 ──────────────────────────────────────────────────────
    def allocate(self, agent_id: str) -> RuntimePlan:
        """为一次启动分配端口与运行期令牌；已在运行/启动中则拒绝重复启动。"""
        with self._lock:
            record = self._procs.get(agent_id)
            running = record is not None and record.proc.poll() is None
            if running or agent_id in self._pending:
                raise RuntimeError("该智能体服务已在运行或正在启动")
            self._pending.add(agent_id)
            try:
                port = _allocate_port()
            except Exception:
                self._pending.discard(agent_id)
                raise
            endpoint = f"http://{_advertise_host()}:{port}"
            return RuntimePlan(port=port, endpoint=endpoint, token=secrets.token_urlsafe(32))

    def launch(
        self,
        agent_id: str,
        plan: RuntimePlan,
        *,
        name: str,
        agent_type: str,
        model: str,
        api_format: str,
        api_key: str,
        base_url: str,
    ) -> int:
        """拉起托管子进程；端口被抢时换端口重试，最终失败时释放启动占位。

        返回 PID。实际生效的端点以 ``info(agent_id)["endpoint"]`` 为准——
        重试会换端口，调用方不能再用传进来的 ``plan.endpoint`` 落库。
        """
        kwargs = {
            "name": name,
            "agent_type": agent_type,
            "model": model,
            "api_format": api_format,
            "api_key": api_key,
            "base_url": base_url,
        }
        last_error = "托管进程启动失败"
        for attempt in range(1, _LAUNCH_ATTEMPTS + 1):
            try:
                return self._launch_impl(agent_id, plan, **kwargs)
            except _EarlyExit as exc:
                last_error = str(exc)
                if attempt >= _LAUNCH_ATTEMPTS:
                    # 用 continue 让循环自然结束（而不是 break），退出路径只有一条
                    continue
                port = _allocate_port()
                plan = RuntimePlan(
                    port=port,
                    endpoint=f"http://{_advertise_host()}:{port}",
                    token=plan.token,
                )
                logger.warning(
                    f"[ManagedAgent] {agent_id[:8]} 启动即退出，"
                    f"换端口 {port} 重试（{attempt + 1}/{_LAUNCH_ATTEMPTS}）：{exc}"
                )
            except BaseException:
                with self._lock:
                    self._pending.discard(agent_id)
                raise
        with self._lock:
            self._pending.discard(agent_id)
        raise RuntimeError(last_error)

    def _launch_impl(
        self,
        agent_id: str,
        plan: RuntimePlan,
        *,
        name: str,
        agent_type: str,
        model: str,
        api_format: str,
        api_key: str,
        base_url: str,
    ) -> int:
        """拉起托管子进程，返回 PID。模型配置只经环境变量传入。"""
        if not _RUNNER.is_file():
            raise RuntimeError("托管运行器缺失，请检查后端部署完整性")
        agent_server = (
            Path(__file__).resolve().parents[3] / "agents" / "shared" / "agent_server.py"
        )
        if not agent_server.is_file():
            raise RuntimeError(
                "托管运行需要 agents/shared/agent_server.py 与后端同机存在"
            )

        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in _ALLOWED_ENV_KEYS
        }
        # 子进程与后端同机：注册/心跳打到本机平台地址
        env["PLATFORM_URL"] = settings.managed_agent_platform_url
        # 心跳响应会带 keepalive 标志（属主 worker 的注册表条目消失 ⇒ False），
        # 连续多次 False 时子进程自行退出，避免属主崩溃后留下无主进程。
        env["MANAGED_KEEPALIVE"] = "1"
        env.update(
            {
                "AGENT_ID": agent_id,
                "AGENT_RUNTIME_TOKEN": plan.token,
                "AGENT_NAME": name,
                "AGENT_TYPE": agent_type,
                "AGENT_PORT": str(plan.port),
                "AGENT_HOST": settings.managed_agent_host,
                "IACP_HEARTBEAT_INTERVAL": str(max(5, settings.agent_heartbeat_interval)),
                "MANAGED_LLM_PROVIDER": "managed",
                "MANAGED_MODEL": model,
                "MANAGED_API_FORMAT": api_format or "openai_chat",
            }
        )
        if base_url:
            env["MANAGED_BASE_URL"] = base_url
        # 本地推理（Ollama/vLLM）常不需要真实密钥，但 OpenAI SDK 要求非空
        env["MANAGED_API_KEY"] = api_key or ("sk-local" if base_url else "")
        # /task 的任务令牌：后端会优先用该 Agent 的专属令牌，这里补共享令牌兜底
        task_token = (settings.agent_task_token or settings.agent_token or "").strip()
        if task_token:
            env["AGENT_TASK_TOKEN"] = task_token

        log_dir = Path(settings.managed_agent_log_dir) if settings.managed_agent_log_dir else _BACKEND_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(ch for ch in agent_id if ch.isalnum() or ch in "-_") or "agent"
        # 句柄生命周期等于子进程：所有权交给 _ManagedProcess，在 stop() 里关闭
        # （启动失败的两条分支会就地关闭），因此这里刻意不用 with。
        log_handle = open(log_dir / f"managed_agent_{safe_name}.log", "ab", buffering=0)

        popen_kwargs: dict[str, Any] = {
            "cwd": str(_BACKEND_DIR),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": log_handle,
            "stderr": log_handle,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen([sys.executable, str(_RUNNER)], **popen_kwargs)
        except Exception:
            log_handle.close()
            raise

        # 子进程若因依赖/路径问题秒退，不能向上返回"启动成功"。
        early_rc = _wait_early_exit(proc)
        if early_rc is not None:
            log_handle.close()
            raise _EarlyExit(
                f"托管进程启动后立即退出（exit_code={early_rc}），请查看日志"
            )

        with self._lock:
            self._pending.discard(agent_id)
            previous = self._procs.get(agent_id)
            self._procs[agent_id] = _ManagedProcess(proc, log_handle, plan)
        # 上一次的进程若已自行退出（崩溃），记录仍在字典里：覆盖它之前先把
        # 日志句柄关掉，否则每次崩溃重启都会泄漏一个 fd。
        if previous is not None:
            try:
                previous.log_handle.close()
            except OSError as exc:
                log_swallowed(__name__, "launch", exc, level="debug")
        logger.info(
            f"[ManagedAgent] 已启动 {name}({agent_id[:8]}) pid={proc.pid} "
            f"endpoint={plan.endpoint}"
        )
        return proc.pid

    # ── 停止 ──────────────────────────────────────────────────────
    def stop(self, agent_id: str) -> bool:
        with self._lock:
            self._pending.discard(agent_id)
            record = self._procs.pop(agent_id, None)
        if record is None:
            return False
        proc = record.proc
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=_TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired as exc:
                # 优雅退出超时：升级为强杀，日志里保留"是谁没退出"
                log_swallowed(__name__, "stop", exc, level="warning")
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired as exc2:
                    # 强杀后仍未回收：进程可能卡在不可中断的系统调用里
                    log_swallowed(__name__, "stop", exc2, level="warning")
            except OSError as exc:
                # terminate 本身失败（句柄已失效/权限不足）同样要留痕
                log_swallowed(__name__, "stop", exc, level="warning")
        try:
            record.log_handle.close()
        except OSError as exc:
            # 日志句柄关闭失败不影响进程回收，但可能泄漏 fd
            log_swallowed(__name__, "stop", exc, level="debug")
        logger.info(f"[ManagedAgent] 已停止 {agent_id[:8]}")
        return True

    def shutdown(self) -> None:
        """后端退出时回收所有托管进程。"""
        with self._lock:
            agent_ids = list(self._procs)
        for agent_id in agent_ids:
            try:
                self.stop(agent_id)
            except Exception as exc:  # noqa: BLE001 - 退出路径不能因单个失败中断
                logger.warning(f"[ManagedAgent] 停止 {agent_id[:8]} 失败: {exc}")


runtime_manager = AgentRuntimeManager()
