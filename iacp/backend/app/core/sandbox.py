"""沙箱验证：让"生成完"变成"编译过、测试过"。

之前所有校验都停在 AST 解析：单个文件 `ast.parse` 通过就算合格。但一个项目
真正跑不跑得起来，取决于跨文件 import、入口能不能加载、依赖缺不缺——这些
只有把文件放成目录、交给解释器/编译器才看得出来。

这里做六级验证，由弱到强：

1. **compile**（硬门槛，默认开启）：`python -m compileall` / `node --check`。
   编译不过 = 项目一定起不来，没得商量。
2. **import**（静态，默认开启）：用 AST 解析全项目的 import，把
   `from app.models import User` 这类"项目内模块写错"直接判出来。
   **不执行任何生成代码**——之前这一步是真的 `import` 入口模块，等于在
   默认配置下把 LLM 生成的顶层代码跑了一遍（连库、读环境变量），和
   "run 有风险所以默认关"自相矛盾。
3. **deps**（宿主路径按需）：Docker 不可用时，把 `requirements.txt` 以
   `--only-binary` 装进项目内 `.sandbox_deps`，供 import/测试/启动使用；
   装不上则降级为"未完整验证"，不把环境问题判成代码错误。
4. **test**（默认开启）：真正运行项目自带测试（Python `pytest`，Node
   `npm test`）。"能 import"离"功能正确"还有距离；测试失败会把问题文件写进
   `broken_files` 触发修复轮，跑不起来则如实标记为 degraded。
5. **typecheck**（TS 项目）：`tsc --noEmit -p tsconfig.json`。只有 `node --check`
   的项目会把类型错误漏成"验证通过"，这是假阳性。缺 tsc / 缺 node_modules
   时跳过并标记 `degraded`，不再谎称"验证通过"。
6. **run**（可选，默认关闭）：真正启动入口进程几秒钟，看它是"活着"还是
   "抛 Traceback 退出"。这是唯一能说"能起来"的证据，但执行 LLM 生成的代码
   有风险，所以做成显式开关（`SANDBOX_RUN_ENABLED`）。

执行一律在临时副本里进行：compileall 会写 `__pycache__`，run 可能写日志、
建 sqlite 文件，都不能污染用户的项目目录。

**子进程环境是白名单构造的**：不再 `os.environ.copy()`。生成代码读不到
`DATABASE_URL` / `OPENAI_API_KEY` / `JWT_SECRET_KEY` / `REDIS_URL` 这些东西，
即使真的执行了，也没法把项目的密钥带走。
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from app.config import settings
from app.core import container
from app.core.observability import log_swallowed
from app.core.process_limits import (
    ProcessLimiter,
    has_limit_failure,
    limit_failed_marker,
)

# 复制到沙箱时跳过的目录：体积大且与验证无关
_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", "venv", ".venv", "env",
    ".idea", ".vscode", "dist", "build", ".pytest_cache", ".mypy_cache",
    ".sandbox", ".iacp", ".sandbox_deps",
}

# compileall 的错误输出形如：
#   *** Error compiling 'app/main.py'...
#   File "app/main.py", line 3
_MAX_ERROR_CHARS = 400

# ─── 启动验证的判据 ──────────────────────────────────────────────────
# 之前只看 returncode：`python app/main.py` 对一个只有 `app = FastAPI()` 的文件
# 会 import 完立刻以 0 退出，于是被记成"启动成功"——项目其实永远不会监听端口。
# 这里必须区分三种情况：
#   1) 进程一直活着（被超时杀掉）      → 真的在提供服务
#   2) 入口声明了启动动作却提前退出    → 启动失败（真 broken）
#   3) 入口没有启动动作、import 完就退 → 只证明了"能导入"，不能算"能起来"
_SERVER_LAUNCH_RE = re.compile(
    r"uvicorn\.run|hypercorn\.|gunicorn|"
    # 排除 asyncio.run(main())：那是一次性脚本的正常收尾，不是"服务启动"
    r"(?<!asyncio)\.run\(|serve_forever\(|runserver|web\.run_app|"
    r"app\.listen\(|https\.createServer\(|\.listen\(",
    re.MULTILINE,
)
# 这些框架的对象出现在入口里，说明入口本应是一个服务，而不是一次性脚本
_SERVICE_FRAME_RE = re.compile(
    r"FastAPI\(|Flask\(|Starlette\(|Sanic\(|Quart\(|"
    r"express\(\)|fastify\(\)|createServer\(|new Koa\(|@nestjs",
    re.MULTILINE,
)
_PORT_IN_USE_RE = re.compile(
    r"Address already in use|Errno 98|Errno 10048|EADDRINUSE|WinError 10048",
    re.IGNORECASE,
)


@dataclass
class StageResult:
    name: str
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: str = ""
    # 本阶段"因为环境/语言不支持而没真验"的原因。带上它，上层才不会把
    # skipped 的阶段当成"验证通过"。
    degraded: str = ""

    def to_dict(self) -> dict:
        data = {"name": self.name, "ok": self.ok}
        if self.errors:
            data["errors"] = self.errors[:10]
        if self.warnings:
            data["warnings"] = self.warnings[:10]
        if self.skipped:
            data["skipped"] = self.skipped
        if self.degraded:
            data["degraded"] = self.degraded
        return data


@dataclass
class SandboxResult:
    ok: bool
    language: str
    stages: list[StageResult] = field(default_factory=list)
    duration_ms: int = 0
    # 编译/导入失败的文件 → 用来定位是哪次生成的产物，便于回灌重试
    broken_files: list[str] = field(default_factory=list)
    # 验证强度不足的原因（没装 tsc、缺依赖…）。ok=True 但有 degraded 时，
    # 语义是"语法/编译过了，但没做完整验证"，不能说成"验证通过"。
    degraded: list[str] = field(default_factory=list)
    # 是否真的跑过一次编译/类型检查。False 表示这一轮什么都没验
    # （语言不支持、目录为空、开关关闭…），此时 ok=True 只代表"没发现问题"，
    # 不代表"验证通过"。
    verified: bool = False

    def to_dict(self) -> dict:
        data = {
            "ok": self.ok,
            "language": self.language,
            "verified": self.verified,
            "duration_ms": self.duration_ms,
            "stages": [s.to_dict() for s in self.stages],
            "broken_files": self.broken_files[:20],
            "errors": [e for s in self.stages for e in s.errors][:10],
            "warnings": [w for s in self.stages for w in s.warnings][:10],
        }
        if self.degraded:
            data["degraded"] = self.degraded[:5]
        return data

    def summary(self) -> str:
        """一行结论，写进项目状态与日志。"""
        if self.ok:
            if not self.verified:
                reason = "；".join(self.degraded) or "没有可验证的内容"
                return f"未做编译验证（{reason}）"
            if self.degraded:
                return "编译通过，但未完成完整验证（" + "；".join(self.degraded) + "）"
            test_stage = next((s for s in self.stages if s.name == "test"), None)
            if (
                test_stage is not None
                and test_stage.ok
                and not test_stage.skipped
                and not test_stage.degraded
            ):
                return "编译与测试验证通过"
            return "编译验证通过"
        parts = []
        for stage in self.stages:
            if stage.errors:
                parts.append(f"{stage.name}: {stage.errors[0]}")
        return "；".join(parts)[:500] or "编译验证未通过"


def _guess_language(files: dict[str, str] | list[str]) -> str:
    """按扩展名投票判断主语言。"""
    names = files.keys() if isinstance(files, dict) else files
    counts: dict[str, int] = {}
    ext_map = {
        ".py": "python",
        ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
        ".ts": "typescript", ".tsx": "typescript",
        ".jsx": "javascript",
    }
    for name in names:
        ext = Path(str(name)).suffix.lower()
        lang = ext_map.get(ext)
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    if not counts:
        return "unknown"
    return max(counts, key=counts.get)  # type: ignore[arg-type]


def _truncate(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（输出已截断）"


def _copy_tree_for_sandbox(src: Path, dst: Path, max_files: int = 400) -> int:
    """把项目复制进临时目录，跳过依赖/缓存目录。返回复制的文件数。"""
    copied = 0
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for name in names:
            if name.endswith((".pyc", ".tmp")):
                continue
            source = Path(root, name)
            try:
                if source.stat().st_size > 2 * 1024 * 1024:
                    continue
            except OSError:
                continue
            try:
                shutil.copy2(source, target_root / name)
                copied += 1
            except OSError as exc:
                logger.debug(f"[Sandbox] 跳过 {source}: {exc}")
            if copied >= max_files:
                return copied
    return copied


# 容器镜像构建上下文的拷贝：与 _copy_tree_for_sandbox 的区别是保留 dist/build
# ——Node 项目的可执行入口（dist/index.js 等）常在里面，漏掉会让容器内的
# 启动探测"找不到入口"，把好项目误判成启动失败。
_CONTAINER_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", "venv", ".venv", "env",
    ".idea", ".vscode", ".pytest_cache", ".mypy_cache", ".iacp", ".sandbox_deps",
}


def _copy_tree_for_container_ctx(src: Path, dst: Path, max_files: int = 800) -> int:
    """为 docker build 准备上下文：排除 node_modules（镜像里用 npm 自己装），
    但保留 dist/build 等产物目录。"""
    copied = 0
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in _CONTAINER_SKIP_DIRS]
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for name in names:
            if name.endswith((".pyc", ".tmp", ".log")):
                continue
            source = Path(root, name)
            try:
                if source.stat().st_size > 8 * 1024 * 1024:
                    continue
            except OSError:
                continue
            try:
                shutil.copy2(source, target_root / name)
                copied += 1
            except OSError as exc:
                logger.debug(f"[Container] 跳过 {source}: {exc}")
            if copied >= max_files:
                return copied
    return copied


# 子进程允许继承的环境变量白名单。刻意**不**包含 DATABASE_URL、OPENAI_API_KEY、
# JWT_SECRET_KEY、REDIS_URL、AGENT_TOKEN 之类的东西：生成代码即使被执行，
# 也拿不到项目密钥。PATH 是跑 python/node 的必需品，其余是 Windows 下
# 子进程启动与临时目录所需的最小集合。
_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "LANG", "LC_ALL", "HOME", "USERPROFILE",
)


def _sandbox_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造沙箱子进程的最小环境变量（白名单，不是全量继承）。"""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONNOUSERSITE": "1",
            # 生成代码可以用它判断"我在沙箱里"，从而不做危险初始化（可选约定）
            "IACP_SANDBOX": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


# Node/V8 启动时会为指针压缩 cage 预留数 GB 虚拟地址空间（只是保留，不提交）。
# 用 RLIMIT_AS=512MB 去限制 node 会直接
# "Fatal process OOM in Failed to reserve virtual memory for CodeRange" 退出，
# 在 Linux 上所有 JS/TS 项目的编译与类型检查都会被判失败（Windows 的 Job
# Object 限制的是提交内存，不受影响，所以本地测不出来）。
# 因此 node 系命令不设地址空间上限，改用 --max-old-space-size 限制堆；
# CPU 时间、进程数与执行超时限制保持不变。
_NODE_BINARIES = frozenset({"node", "nodejs", "npx", "npm", "tsc", "ts-node"})


def _is_node_command(args: list[str]) -> bool:
    exe = str(args[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
    return exe in _NODE_BINARIES or exe.startswith("node")


async def _run_cmd(
    args: list[str],
    cwd: Path,
    timeout: int,
    env_extra: dict[str, str] | None = None,
    *,
    limited: bool = False,
) -> tuple[int, str, str]:
    """跑一个子进程，返回 (returncode, stdout, stderr)。

    limited=True 时施加 OS 级资源限制（CPU/内存/进程数），并在超时时杀掉
    整个进程树——`proc.kill()` 只杀直接子进程，孙进程会变成孤儿继续跑。
    限制未能生效时在 stderr 留标记，由调用方如实记 degraded。
    """
    node_cmd = _is_node_command(args)
    if node_cmd:
        # 堆上限取配置内存的一半（至少 128MB、至多 512MB）：既保留内存约束，
        # 又不让 node 因为虚拟地址预留直接起不来。
        heap_mb = max(128, min(settings.sandbox_memory_mb // 2, 512))
        existing = (env_extra or {}).get("NODE_OPTIONS", "")
        env_extra = {
            **(env_extra or {}),
            "NODE_OPTIONS": f"{existing} --max-old-space-size={heap_mb}".strip(),
        }
    env = _sandbox_env(env_extra)
    limiter: ProcessLimiter | None = None
    limit_failure = ""
    kwargs: dict = {}
    if limited:
        limiter = ProcessLimiter(
            memory_mb=settings.sandbox_memory_mb,
            cpu_seconds=settings.sandbox_cpu_limit_seconds,
            max_processes=settings.sandbox_max_processes,
            limit_address_space=not node_cmd,
        )
        if not limiter.create_job():
            # 常见于父进程已在一个 Windows Job 里（CI / 托管运行环境）。
            # 严格模式必须在这里就拒绝：过去这里只记了 failure 却继续 spawn，
            # 结果是"声明要求限制、实际无限制地执行了生成代码"。
            limit_failure = "创建 Job Object 失败"
            if settings.sandbox_require_limits:
                limiter.close()
                return 126, "", limit_failed_marker(limit_failure + "，已拒绝执行")
            limiter.close()
            limiter = None
        elif sys.platform != "win32":  # pragma: no cover - 仅 Linux/macOS 分支
            kwargs["preexec_fn"] = limiter.preexec_fn()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
            **kwargs,
        )
    except FileNotFoundError:
        if limiter:
            limiter.close()
        return 127, "", f"命令不存在: {args[0]}"
    except OSError as exc:
        if limiter:
            limiter.close()
        return 126, "", f"无法启动命令: {exc}"

    if limiter is not None and sys.platform == "win32":
        if not limiter.attach(proc):
            # 父 Job 不允许嵌套时无法挂靠。默认继续执行并标记，
            # 严格模式下终止进程树，绝不允许"无限制地执行生成代码"。
            limit_failure = "进程未能加入 Job Object"
            if settings.sandbox_require_limits:
                # TerminateJobObject 只能杀 job 里的进程；没挂进去时它什么也
                # 不会做。必须再直接 kill 一次子进程，否则下面的 wait() 会
                # 一直等到生成代码自己退出（长任务就是无限等待）。
                limiter.terminate_tree(proc)
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except Exception as exc:
                    log_swallowed(__name__, "_run_cmd", exc, level="warning")
                limiter.close()
                return 126, "", limit_failed_marker(limit_failure + "，已终止")

    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        # 关键：不能只 proc.kill()——生成代码 fork/spawn 的孙进程会留下来。
        if limiter is not None:
            limiter.terminate_tree(proc)
        # 但反过来也不成立：attach 失败时进程根本不在 job 里，
        # TerminateJobObject 杀不到它，超时就会退化成"等它自己结束"。
        # 两条路都走，并给 wait 加硬上限。
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception as exc:
            log_swallowed(__name__, "_run_cmd", exc, level="warning")
        finally:
            if limiter is not None:
                limiter.close()
        return 124, "", f"执行超时（>{timeout}s）"
    finally:
        if limiter is not None:
            limiter.close()

    err_text = err.decode("utf-8", errors="replace")
    if limit_failure:
        err_text = limit_failed_marker(limit_failure) + "\n" + err_text
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace"),
        err_text,
    )


async def _execute_generated(
    root: Path,
    language: str,
    host_args: list[str],
    container_args: list[str],
    timeout: int,
    env_extra: dict[str, str] | None = None,
    build_context: Path | None = None,
) -> tuple[int, str, str, str]:
    """执行生成代码的统一入口：优先容器隔离，回退主机进程限制。

    返回 (code, out, err, isolation_note)。note 永远非空，调用方要把它写进
    stage.warnings（它是"这次执行的环境"的如实描述）：
    - 容器模式：无网络（--network none）、代码在镜像内（不挂载宿主目录）
    - 主机模式 / 容器回退：只限制 CPU/内存/进程数，无网络与文件系统隔离，
      此时 note 还会作为 degraded 原因，阻止结论写成"验证通过"。
    容器不可用时 err 里可能带 [SANDBOX_ISOLATION_UNAVAILABLE] 标记
    （SANDBOX_DOCKER_ISOLATION=on 的 fail-closed 行为）。

    build_context：docker build 的上下文目录，缺省用 root。Node 项目必须传
    一个不含 node_modules 的副本，否则 host 的 Windows 依赖会被 COPY 进
    Linux 镜像，覆盖掉 npm 刚装好的那一份。
    """
    mode = container.isolation_mode()
    if mode != "off":
        tag, build_note = await container.ensure_image(
            language, build_context or root, settings.sandbox_docker_build_timeout
        )
        if tag:
            cenv = {
                k: v for k, v in (env_extra or {}).items()
                if k != "PYTHONPATH"  # 容器内路径是 /work，主机路径无意义
            }
            code, out, err = await container.run_in_container(
                tag, container_args, timeout=timeout, env_extra=cenv
            )
            note = (
                "在 Docker 容器内执行：无网络（--network none），"
                "代码打包在镜像内、不挂载宿主目录，容器资源由运行时限制"
            )
            return code, out, err, note
        if mode == "on":
            # 严格模式：拿不到容器就不执行生成代码
            return (
                126, "",
                f"{container.ISOLATION_REFUSAL_MARK} 容器隔离不可用"
                f"（{build_note}），已拒绝执行（SANDBOX_DOCKER_ISOLATION=on）",
                "容器隔离不可用，已拒绝执行",
            )
        # auto：回退主机，但要如实说明降级
        code, out, err = await _run_cmd(
            host_args, cwd=root, timeout=timeout,
            env_extra=env_extra, limited=True,
        )
        note = (
            f"容器隔离不可用（{build_note}），回退主机执行："
            "只限制 CPU/内存/进程数，无网络与文件系统隔离"
        )
        return code, out, err, note

    code, out, err = await _run_cmd(
        host_args, cwd=root, timeout=timeout,
        env_extra=env_extra, limited=True,
    )
    return (
        code, out, err,
        "沙箱只限制 CPU/内存/进程数，不隔离网络与文件系统",
    )


_COMPILE_ERR_RE = re.compile(r"\*\*\* Error compiling '([^']+)'", re.MULTILINE)


def _parse_compileall(stderr: str, stdout: str) -> tuple[list[str], list[str]]:
    """从 compileall 输出里提取 (错误, 出错文件)。"""
    text = (stderr or "") + "\n" + (stdout or "")
    errors: list[str] = []
    files: list[str] = []
    if not text.strip():
        return errors, files

    # 按 "*** Error compiling" 切块，每块保留文件名与第一行原因
    chunks = re.split(r"(?=\*\*\* Error compiling )", text)
    for chunk in chunks:
        match = _COMPILE_ERR_RE.search(chunk)
        if not match:
            continue
        path = match.group(1)
        body = chunk[match.end():].strip()
        # 取 File/line 与最后一行异常类型
        reason_lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        reason = " | ".join(reason_lines[:3])
        files.append(path)
        errors.append(f"{path}: {_truncate(reason, _MAX_ERROR_CHARS)}")

    if not errors and text.strip():
        errors.append(_truncate(text, 1200))
    return errors, files


def _relativize(path: str, root: Path) -> str:
    """把沙箱里的路径（绝对或 ./ 开头）收敛成项目相对路径。"""
    raw = str(path).replace("\\", "/")
    if not raw:
        return raw
    probe = Path(raw)
    if probe.is_absolute():
        try:
            return probe.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return probe.name
    while raw.startswith("./"):
        raw = raw[2:]
    # compileall 在 Windows 上会输出 `.\main.py` 这种混合分隔符，转义后可能
    # 变成 `.//main.py`，这里统一收敛掉多余分隔符
    return re.sub(r"/+", "/", raw).lstrip("/")


async def _compile_python(root: Path, timeout: int) -> StageResult:
    # -q 只报错；-f 强制重编译（否则可能命中旧的 pyc）。
    # 传 "." 而不是绝对路径：错误信息里就是相对项目根的路径，用户能直接对上文件。
    code, out, err = await _run_cmd(
        [sys.executable, "-m", "compileall", "-q", "-f", "."],
        cwd=root,
        timeout=timeout,
    )
    if code == 127:
        return StageResult("compile", False, errors=[err])
    errors, files = _parse_compileall(err, out)
    # 错误信息里的路径去壳，避免在 API/前端暴露沙箱临时目录
    cleaned: list[str] = []
    for err in errors:
        text = err.replace(str(root), "").replace("\\", "/").replace("/./", "/").strip()
        while text.startswith("/"):
            text = text[1:]
        cleaned.append(text)
    stage = StageResult("compile", ok=(code == 0 and not errors), errors=cleaned)
    stage.warnings.extend(f"__broken__:{f}" for f in files)  # 由调用方回收
    return stage


def _module_name_for(path: str) -> str:
    rel = path.replace("\\", "/").lstrip("./")
    if rel.endswith(".py"):
        rel = rel[:-3]
    return rel.replace("/", ".")


def _top_level_modules(root: Path) -> set[str]:
    """项目里的顶层模块名（目录或 .py）。用来区分"项目内模块"和"第三方包"。"""
    names: set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        return names
    for item in entries:
        name = item.name
        if item.is_dir():
            if name in _SKIP_DIRS or name.startswith("."):
                continue
            names.add(name)
        elif name.endswith(".py"):
            names.add(name[:-3])
    return names


def _local_module_exists(root: Path, parts: list[str]) -> bool:
    """parts 是否是项目里真实存在的模块路径（包目录或 .py 文件）。"""
    if not parts or any(not p for p in parts):
        return False
    current = root
    for index, segment in enumerate(parts):
        package = current / segment
        module = current / f"{segment}.py"
        if package.is_dir():
            current = package
            continue
        if module.is_file():
            # 文件模块后面不能再接子模块：a/b.py 存在不代表 a.b.c 存在
            return index == len(parts) - 1
        return False
    return True


def _static_import_check(root: Path) -> tuple[StageResult, list[str]]:
    """静态检查跨文件 import：只解析 AST，不执行任何生成代码。

    `from app.models import User` 而项目里只有 `models/user.py`，是生成代码最
    常见的"语法全对但跑不起来"。以前靠真实 `import` 入口模块来发现，代价是
    默认配置下就把 LLM 生成的顶层代码跑了一遍（连数据库、读环境变量）。AST
    解析能拿到同样的结论，而且零执行。
    """
    stage = StageResult("import", True)
    internal = _top_level_modules(root)
    missing_external: set[str] = set()
    errors: list[str] = []
    broken: list[str] = []
    dynamic_sites: list[str] = []
    spec_cache: dict[str, bool] = {}

    def is_installed(top: str) -> bool:
        if top not in spec_cache:
            try:
                spec_cache[top] = importlib.util.find_spec(top) is not None
            except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
                spec_cache[top] = False
        return spec_cache[top]

    def flag_error(rel: str, lineno: int, name: str) -> None:
        errors.append(
            f"{rel}:{lineno} 内部模块缺失 —— 导入 {name} 在项目里找不到对应文件"
        )
        if rel not in broken:
            broken.append(rel)

    for rel in _iter_rel_paths(root):
        if not rel.endswith(".py"):
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue  # 语法错误由 compile 阶段负责，这里不重复报

        package_parts = rel[:-3].split("/")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if parts[0] not in internal:
                        if not is_installed(parts[0]):
                            missing_external.add(parts[0])
                        continue
                    if not _local_module_exists(root, parts):
                        flag_error(rel, getattr(node, "lineno", 0), alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    up = node.level - 1
                    if up > len(package_parts):
                        continue
                    base = package_parts[: len(package_parts) - up]
                    mod_parts = [p for p in (node.module or "").split(".") if p]
                    target = base + mod_parts
                    if target and not _local_module_exists(root, target):
                        flag_error(
                            rel, getattr(node, "lineno", 0),
                            "." * node.level + (node.module or ""),
                        )
                    continue
                if not node.module:  # pragma: no cover - 相对导入已在上方分支返回
                    continue
                parts = node.module.split(".")
                if parts[0] not in internal:
                    if not is_installed(parts[0]):
                        missing_external.add(parts[0])
                    continue
                if not _local_module_exists(root, parts):
                    flag_error(rel, getattr(node, "lineno", 0), node.module)
            elif isinstance(node, ast.Call):
                # 动态导入：__import__("x") / importlib.import_module("x")。
                # 参数是字符串字面量时可以静态解析；否则静态检查覆盖不到，
                # 必须如实降级，不能装作"检查通过"。
                func = node.func
                is_dynamic = (
                    isinstance(func, ast.Name) and func.id == "__import__"
                ) or (
                    isinstance(func, ast.Attribute) and func.attr == "import_module"
                )
                if not is_dynamic or not node.args:
                    continue
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    parts = first.value.split(".")
                    if parts[0] in internal:
                        if not _local_module_exists(root, parts):
                            flag_error(
                                rel, getattr(node, "lineno", 0), first.value
                            )
                    elif not is_installed(parts[0]):
                        missing_external.add(parts[0])
                else:
                    dynamic_sites.append(
                        f"{rel}:{getattr(node, 'lineno', 0)}"
                    )

    if missing_external:
        stage.warnings.append(
            "项目内未安装的第三方依赖："
            + ", ".join(sorted(missing_external)[:5])
            + "，这些导入未做验证"
        )
    if dynamic_sites:
        hint = (
            ""
            if settings.sandbox_import_exec
            else "；开启 SANDBOX_IMPORT_EXEC 可实测导入"
        )
        stage.degraded = (
            f"存在 {len(dynamic_sites)} 处无法静态解析的动态导入"
            f"（__import__ / importlib.import_module），静态检查覆盖不到："
            f"{', '.join(dynamic_sites[:5])}{hint}"
        )
    if errors:
        stage.ok = False
        stage.errors.extend(errors[:10])
    return stage, broken


_PY_TEST_FILE_RE = re.compile(r"(^|/)(test_[^/]+|[^/]+_test)\.py$")
_PYTEST_SUMMARY_RE = re.compile(
    r"=+\s*([^=\n]*(?:passed|failed|error|skipped)[^=\n]*)\s*=+", re.IGNORECASE
)
_PYTEST_FAILED_RE = re.compile(r"^\s*(?:FAILED|ERROR)\s+([^\s:]+)", re.MULTILINE)


def _find_python_tests(root: Path) -> list[str]:
    """社区约定的 Python 测试文件：test_*.py / *_test.py。"""
    return [
        rel for rel in _iter_rel_paths(root)
        if rel.endswith(".py") and _PY_TEST_FILE_RE.search(rel)
    ]


def _pytest_summary(text: str) -> str:
    matches = _PYTEST_SUMMARY_RE.findall(text or "")
    if matches:
        return "pytest: " + " ".join(matches[-1].split())[:200]
    # `pytest -q` 的结尾可能只有 "1 passed in 0.02s"，没有 ===== 分隔线
    for line in reversed((text or "").splitlines()):
        if re.search(r"\b\d+\s+(?:passed|failed|error|skipped)\b", line, re.I):
            return "pytest: " + line.strip("= ")[:200]
    return ""


def _pytest_failed_files(text: str, known: list[str]) -> list[str]:
    files = [
        path.replace("\\", "/")
        for path in _PYTEST_FAILED_RE.findall(text or "")
        if path.replace("\\", "/") in known
    ]
    if not files and known:
        # 收集阶段就失败（如 conftest 导入错误）时没有 FAILED 行，退化为
        # 把第一个测试文件作为问题现场，供修复轮定位测试节点。
        files = [known[0]]
    return list(dict.fromkeys(files))


def _pythonpath(root: Path, deps_dir: str = "") -> str:
    paths = [str(root)]
    if deps_dir:
        paths.append(deps_dir)
    return os.pathsep.join(paths)


def _has_requirements(root: Path) -> bool:
    req = root / "requirements.txt"
    if not req.is_file():
        return False
    for line in req.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            return True
    return False


async def _install_host_deps(
    root: Path, timeout: int
) -> tuple[StageResult | None, str]:
    """宿主路径的依赖安装：把 requirements 装进项目内临时 target。

    只在"这一轮确实会在主机上执行生成代码"时做：
    - isolation=off，或 auto 且 Docker 不可用；
    - isolation=on 时容器不可用会直接拒绝执行，不在主机装依赖；
    - Docker 可用时不装，镜像构建阶段已经装过同样的 requirements。
    """
    if not _has_requirements(root):
        return None, ""
    mode = container.isolation_mode()
    if mode == "on":
        return None, ""
    if mode == "auto" and await container.docker_ready():
        return None, ""

    deps_dir = root / ".sandbox_deps"
    shutil.rmtree(deps_dir, ignore_errors=True)
    deps_dir.mkdir(parents=True, exist_ok=True)
    code, out, err = await _run_cmd(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-warn-script-location",
            "--no-cache-dir",
            # 只装 wheel，避免构建 sdist 时执行第三方 setup.py
            "--only-binary=:all:",
            "--timeout",
            "30",
            "--retries",
            "1",
            "--target",
            str(deps_dir),
            "-r",
            str(root / "requirements.txt"),
        ],
        cwd=root,
        timeout=timeout,
        env_extra={"PIP_NO_INPUT": "1", "PYTHONPATH": str(root)},
        limited=True,
    )

    stage = StageResult("deps", True)
    if code == 0:
        stage.warnings.append(f"宿主依赖已安装到 {deps_dir.name}（--only-binary）")
        return stage, str(deps_dir)

    # 环境装不上依赖不是生成代码的错：不判 broken，但必须让结论变成"未完整验证"。
    stage.skipped = "依赖安装失败"
    stage.degraded = (
        f"requirements.txt 依赖安装失败（退出码 {code}），"
        f"已跳过 import/测试/启动验证：{_truncate(err or out, 400)}"
    )
    return stage, ""


async def _run_python_tests(
    root: Path, test_files: list[str], timeout: int, deps_dir: str = ""
) -> tuple[StageResult, list[str]]:
    """真正运行生成的 pytest 测试，而不是只看测试文件"长得像测试"。"""
    stage = StageResult("test", True)
    if not test_files:
        stage.skipped = "未发现测试文件"
        stage.warnings.append("未发现测试文件，功能正确性没有测试证据")
        return stage, []

    files = test_files[:50]
    code, out, err, iso_note = await _execute_generated(
        root,
        "python",
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files],
        ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", *files],
        timeout,
        env_extra={
            "PYTHONPATH": _pythonpath(root, deps_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
    )
    stage.warnings.append(iso_note)
    combined = (err or "") + "\n" + (out or "")

    if err.startswith(container.ISOLATION_REFUSAL_MARK):
        stage.skipped = "容器隔离不可用"
        stage.degraded = err.strip().splitlines()[0]
        return stage, []
    if iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note
    if has_limit_failure(err):
        if settings.sandbox_require_limits:
            stage.ok = False
            stage.errors.append(err.strip().splitlines()[0])
            return stage, []
        stage.degraded = "沙箱 OS 级资源限制未生效，本次测试执行没有 CPU/内存/进程数上限"

    if "No module named 'pytest'" in combined or "No module named pytest" in combined:
        stage.skipped = "未安装 pytest"
        stage.degraded = "发现测试文件但运行器 pytest 不可用，未执行测试"
        return stage, []

    summary = _pytest_summary(combined)
    if summary:
        stage.warnings.append(summary)

    if re.search(r"collected 0 items|no tests ran", combined, re.IGNORECASE):
        # 有测试文件但没有可执行用例：不能据此宣称功能正确，也不该把项目判死
        stage.skipped = "没有可执行用例"
        stage.degraded = "发现测试文件但没有可执行用例，功能正确性未验证"
        return stage, []

    if code == 0:
        return stage, []

    failed = _pytest_failed_files(combined, test_files)
    stage.ok = False
    stage.errors.append(
        f"生成的测试未通过（退出码 {code}）：{_truncate(combined, 1500)}"
    )
    return stage, failed


async def _import_entry(
    root: Path, entry: str, timeout: int, deps_dir: str = ""
) -> StageResult:
    """真实 import 入口模块（**会执行顶层代码**，仅在显式开启时使用）。

    `-E -s -B`：忽略 PYTHON* 环境变量、不加载用户 site-packages、不写 pyc。
    配合 `_sandbox_env` 的白名单环境，生成代码拿不到项目密钥。
    """
    module = _module_name_for(entry)
    if module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    if not module:
        return StageResult("import-exec", True, skipped="入口路径无效")

    # `-E` 会忽略 PYTHONPATH；宿主依赖目录改用 -c 显式插入 sys.path
    import_code = f"import {module}"
    if deps_dir:
        import_code = f"import sys; sys.path.insert(0, {deps_dir!r}); import {module}"
    code, out, err, iso_note = await _execute_generated(
        root, "python",
        [sys.executable, "-E", "-s", "-B", "-c", import_code],
        ["python3", "-E", "-s", "-B", "-c", import_code],
        timeout,
    )
    text = (err or "") + "\n" + (out or "")
    stage = StageResult("import-exec", True)
    stage.warnings.append(iso_note)
    if err.startswith(container.ISOLATION_REFUSAL_MARK) or (
        has_limit_failure(err) and settings.sandbox_require_limits
    ):
        stage.ok = False
        stage.errors.append(err.strip().splitlines()[0])
        return stage
    if has_limit_failure(err):
        stage.degraded = "沙箱 OS 级资源限制未生效，本次执行没有 CPU/内存/进程数上限"
    elif iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note

    if code == 0:
        return stage

    if "ModuleNotFoundError" in text or "ImportError" in text:
        missing = re.findall(r"No module named '([^']+)'", text)
        internal = _top_level_modules(root)
        external = [m for m in missing if m.split(".")[0] not in internal]
        if external:
            # 缺第三方依赖不是生成代码的错误：项目没装依赖而已
            stage.warnings.append(
                f"缺少第三方依赖 {', '.join(sorted(set(external))[:5])}，无法完成导入探测"
            )
            stage.skipped = "缺少依赖"
            return stage
        stage.ok = False
        stage.errors.append(f"入口 {entry} 导入失败（内部模块缺失）: {_truncate(text, 800)}")
        return stage

    if "SyntaxError" in text:
        stage.ok = False
        stage.errors.append(f"入口 {entry} 语法错误: {_truncate(text, 800)}")
        return stage

    # 其它运行期异常（连不上 DB、缺环境变量…）不算编译失败，但要让人看见
    stage.warnings.append(f"入口 {entry} 导入时抛出异常: {_truncate(text, 500)}")
    return stage


def _iter_rel_paths(root: Path) -> list[str]:
    out: list[str] = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in names:
            out.append(str(Path(base, name).relative_to(root)).replace("\\", "/"))
    return out


def _pick_entries(root: Path, entry_points: list[str] | None) -> list[str]:
    """入口候选：规划声明的入口 + 常见约定路径 + 常见约定文件名。"""
    candidates: list[str] = []
    for item in entry_points or []:
        rel = str(item).replace("\\", "/").lstrip("/")
        if rel and (root / rel).is_file():
            candidates.append(rel)
    # 只扫根目录会漏掉最常见的 FastAPI 布局（app/main.py / src/main.py）：
    # 规划没给 entry_points 时，run 阶段会一个候选都找不到，于是"启动验证"
    # 悄悄变成什么都不做。补上约定俗成的一层子目录。
    for prefix in ("", "app/", "src/", "backend/", "server/", "api/", "web/"):
        for name in ("main.py", "app.py", "run.py", "server.py", "manage.py"):
            rel = f"{prefix}{name}"
            if (root / rel).is_file() and rel not in candidates:
                candidates.append(rel)
    # 去掉 __init__.py（导入它没有意义）
    return [c for c in candidates if not c.endswith("__init__.py")][:3]


def _read_entry_text(root: Path, entry: str) -> str:
    try:
        return (root / entry).read_text(encoding="utf-8", errors="replace")[:200_000]
    except OSError:
        return ""


def _find_service_file(root: Path, entries: list[str]) -> str:
    """找一个"看起来是服务"的 Python 文件，用于在没跑启动验证时如实提示。

    先看入口候选；没有入口再扫前若干个 .py（上限 80，避免大项目把验证拖慢）。
    """
    for entry in entries:
        if _SERVICE_FRAME_RE.search(_read_entry_text(root, entry)):
            return entry
    scanned = 0
    for rel in _iter_rel_paths(root):
        if not rel.endswith(".py"):
            continue
        scanned += 1
        if scanned > 80:
            break
        if _SERVICE_FRAME_RE.search(_read_entry_text(root, rel)):
            return rel
    return ""


async def _run_probe(
    root: Path, entry: str, timeout: int, deps_dir: str = ""
) -> StageResult:
    """真正启动入口，判断它是"在提供服务"还是"跑完就退"。

    三种判定（不再拿 returncode=0 当成启动成功）：

    - 超时仍存活（124）        → 服务起来了
    - 提前退出且入口有启动动作 → 失败：声明要起服务，却立刻退出了
    - 提前退出且入口无启动动作 → degraded：只证明"能导入"，没验证"能提供服务"
    - 非 0 退出               → 失败；端口被占用属环境问题，记为 degraded
    """
    stage = StageResult("run", True)
    source = _read_entry_text(root, entry)
    declares_service = bool(_SERVICE_FRAME_RE.search(source))
    has_launch = bool(_SERVER_LAUNCH_RE.search(source))

    code, out, err, iso_note = await _execute_generated(
        root, "python",
        [sys.executable, entry],
        ["python3", entry],
        timeout,
        env_extra={"PYTHONPATH": _pythonpath(root, deps_dir), "PYTHONUNBUFFERED": "1"},
    )
    stage.warnings.append(iso_note)
    if iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note
    combined = (err or "") + "\n" + (out or "")
    if err.startswith(container.ISOLATION_REFUSAL_MARK) or (
        has_limit_failure(err) and settings.sandbox_require_limits
    ):
        stage.ok = False
        stage.errors.append(err.strip().splitlines()[0])
        return stage
    if has_limit_failure(err):
        stage.degraded = "沙箱 OS 级资源限制未生效，本次执行没有 CPU/内存/进程数上限"

    if code == 124:
        # 超时被杀 = 进程一直在跑，视为启动成功
        return stage

    if _PORT_IN_USE_RE.search(combined):
        # 端口被占用不是生成代码的错（本机已有服务在跑），不能判成"项目坏了"，
        # 但也不能说"启动成功"——这一轮确实没验到。
        stage.degraded = f"入口 {entry} 启动时端口被占用，未能完成启动验证"
        return stage

    if code != 0:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 启动后退出（code={code}）: {_truncate(combined, 1500)}"
        )
        return stage

    if not declares_service:
        # 本来就不是服务：跑完退出是正常行为，这一轮确实验证了它能跑
        return stage

    # code == 0：进程正常退出，但它声明要起服务，说明启动根本没发生。
    if has_launch:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 声明了启动动作，但进程在 {timeout}s 内直接退出"
            "（服务没有开始监听）。常见原因：启动调用写在 `if __name__ == \"__main__\"` "
            "之外却没被执行、或启动后立刻走到退出分支"
        )
        return stage

    # 仍然 ok：这不是"项目坏了"，只是"这一项没验到"。degraded 会一路汇总到
    # 项目结论，避免页面把"能导入"写成"验证通过"。
    stage.degraded = (
        f"入口 {entry} 没有服务启动块（未调用 uvicorn.run/app.run/listen 等），"
        "只能确认可以被导入，未能验证服务能否启动"
    )
    return stage


# ─── JS/TS 启动验证 ──────────────────────────────────────────────────
# 与 Python 侧同样的判据：进程一直活着才算"服务起来了"。tsc --noEmit 通过
# 只能说明类型没问题，express 项目照样可能一启动就崩。
_JS_SERVICE_RE = re.compile(
    r"createServer\(|\.listen\(|express\(\)|fastify\(\)|new Koa\(|"
    r"new Hapi\(|app\.start\(|server\.start\(",
)
_JS_ENTRY_CANDIDATES = (
    "index.js", "app.js", "server.js", "main.js",
    "src/index.js", "src/server.js", "dist/index.js", "dist/server.js",
    "build/index.js", "build/server.js", "out/index.js",
)


def _read_package_json(root: Path) -> dict:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _find_js_entry(root: Path) -> tuple[str, str]:
    """返回 (入口相对路径, 备注)。备注 ts-source = node 无法直接启动。"""
    pkg = _read_package_json(root)
    candidates: list[str] = []
    main = pkg.get("main")
    if isinstance(main, str) and main.strip():
        candidates.append(main.strip())
    scripts = pkg.get("scripts")
    start = scripts.get("start") if isinstance(scripts, dict) else None
    if isinstance(start, str):
        match = re.search(r"\b(?:node|ts-node|npx\s+ts-node)\s+([^\s&|]+)", start)
        if match:
            candidates.append(match.group(1))
    candidates.extend(_JS_ENTRY_CANDIDATES)
    for raw in candidates:
        rel = str(raw or "").replace("\\", "/").lstrip("/")
        if not rel or ".." in rel:
            continue
        if (root / rel).is_file():
            return rel, ""
    for rel in ("src/index.ts", "index.ts", "src/server.ts", "src/main.ts", "main.ts"):
        if (root / rel).is_file():
            return rel, "ts-source"
    return "", ""


def _js_service_file(root: Path) -> str:
    """找一个看起来是常驻服务的 JS/TS 文件（上限 80 个，避免拖慢验证）。"""
    entry, note = _find_js_entry(root)
    if entry and not note and _JS_SERVICE_RE.search(_read_entry_text(root, entry)):
        return entry
    scanned = 0
    for rel in _iter_rel_paths(root):
        if not rel.endswith((".js", ".ts", ".mjs", ".cjs")):
            continue
        scanned += 1
        if scanned > 80:
            break
        if _JS_SERVICE_RE.search(_read_entry_text(root, rel)):
            return rel
    return ""


async def _run_node_probe(root: Path, entry: str, timeout: int) -> StageResult:
    """真正启动 Node 入口，判据与 Python 侧一致。

    容器隔离模式下从不含 node_modules 的临时副本构建镜像（依赖由镜像里的
    npm 安装，不能用 host 的 Windows 依赖），代码打进镜像、运行时不挂载宿主
    目录；拿不到容器时回退 host 原始目录（那里有 node_modules）。
    """
    stage = StageResult("run", True)
    declares_service = bool(_JS_SERVICE_RE.search(_read_entry_text(root, entry)))
    lang_for_image = (
        "typescript" if entry.endswith((".ts", ".tsx")) else "javascript"
    )

    build_ctx: Path | None = None
    iso_note = ""
    if container.isolation_mode() != "off":
        build_ctx = Path(tempfile.mkdtemp(prefix="iacp_node_ctx_"))
        _copy_tree_for_container_ctx(root, build_ctx)

    try:
        code, out, err, iso_note = await _execute_generated(
            root, lang_for_image,
            ["node", entry],
            ["node", entry],
            timeout,
            env_extra={"NODE_ENV": "sandbox"},
            build_context=build_ctx,
        )
    finally:
        if build_ctx is not None:
            shutil.rmtree(build_ctx, ignore_errors=True)

    stage.warnings.append(iso_note)
    if iso_note.startswith("容器隔离不可用"):
        stage.degraded = iso_note
    combined = (err or "") + "\n" + (out or "")
    if err.startswith(container.ISOLATION_REFUSAL_MARK) or (
        has_limit_failure(err) and settings.sandbox_require_limits
    ):
        stage.ok = False
        stage.errors.append(err.strip().splitlines()[0])
        return stage
    if has_limit_failure(err):
        stage.degraded = "沙箱 OS 级资源限制未生效，本次执行没有 CPU/内存/进程数上限"
    if code == 124:
        return stage
    if _PORT_IN_USE_RE.search(combined):
        stage.degraded = f"入口 {entry} 启动时端口被占用，未能完成启动验证"
        return stage
    if code != 0:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 启动后退出（code={code}）: {_truncate(combined, 1500)}"
        )
        return stage
    if declares_service:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 声明了服务监听，但进程在 {timeout}s 内直接退出"
            "（服务没有开始监听端口）"
        )
    return stage


_NODE_TEST_FILE_RE = re.compile(
    r"\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$", re.IGNORECASE
)


def _find_node_tests(root: Path) -> bool:
    """package.json 里有真实 test 脚本，或存在 *.test / *.spec / __tests__。"""
    pkg = _read_package_json(root)
    scripts = pkg.get("scripts")
    test_script = scripts.get("test") if isinstance(scripts, dict) else None
    if (
        isinstance(test_script, str)
        and test_script.strip()
        and "no test specified" not in test_script.lower()
    ):
        return True
    return any(
        _NODE_TEST_FILE_RE.search(rel) or "/__tests__/" in f"/{rel}"
        for rel in _iter_rel_paths(root)
    )


async def _run_node_tests(
    root: Path, timeout: int
) -> tuple[StageResult, list[str]]:
    """尽力运行前端测试；缺依赖/运行器时如实降级，不伪装成通过。"""
    stage = StageResult("test", True)
    if not _find_node_tests(root):
        stage.skipped = "未发现测试文件"
        stage.warnings.append("未发现测试文件，功能正确性没有测试证据")
        return stage, []
    if not (root / "node_modules").is_dir():
        stage.skipped = "未安装依赖"
        stage.degraded = "发现前端测试文件，但 node_modules 缺失，未执行测试"
        return stage, []
    if container.isolation_mode() == "on":
        # 容器隔离开启时，主机执行 npm test 会绕过隔离承诺；容器镜像默认
        # --omit=dev，也装不出 vitest 等测试依赖，只能如实记降级。
        stage.skipped = "容器隔离模式"
        stage.degraded = "容器隔离模式（on）不在主机执行 npm test，前端测试未运行"
        return stage, []
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        stage.skipped = "未安装 npm"
        stage.degraded = "发现前端测试文件但环境缺少 npm，未执行测试"
        return stage, []

    code, out, err = await _run_cmd(
        [npm, "test"],
        cwd=root,
        timeout=timeout,
        env_extra={"CI": "1"},
        limited=True,
    )
    combined = (err or "") + "\n" + (out or "")
    if has_limit_failure(err):
        if settings.sandbox_require_limits:
            stage.ok = False
            stage.errors.append(err.strip().splitlines()[0])
            return stage, []
        stage.degraded = "沙箱 OS 级资源限制未生效，本次测试执行没有 CPU/内存/进程数上限"
    if code == 0:
        return stage, []
    stage.ok = False
    stage.errors.append(
        f"前端测试未通过（退出码 {code}）：{_truncate(combined, 1500)}"
    )
    test_files = [
        rel for rel in _iter_rel_paths(root) if _NODE_TEST_FILE_RE.search(rel)
    ]
    return stage, test_files[:5]


async def _compile_node(root: Path, timeout: int) -> StageResult:
    stage = StageResult("compile", True)
    js_files = [
        p for p in _iter_rel_paths(root)
        if p.endswith((".js", ".mjs", ".cjs"))
    ]
    if not js_files:
        stage.skipped = "没有可直接检查的 JS 文件"
        return stage

    code, _out, err = await _run_cmd(["node", "--version"], cwd=root, timeout=15)
    if code != 0:
        stage.skipped = "未安装 node，跳过 JS 语法检查"
        # 环境缺 node 不是代码的错，但也不能算"验证通过"
        stage.warnings.append(_truncate(err, 300))
        # degraded 必须是可读文本：它会被收进项目结论，布尔值会显示成 "true"
        stage.degraded = "环境缺少 node，JS 语法检查未执行"
        return stage

    for rel in js_files[:80]:
        code, _out, err = await _run_cmd(
            ["node", "--check", rel], cwd=root, timeout=20, limited=True
        )
        if code != 0:
            stage.ok = False
            stage.errors.append(f"{rel}: {_truncate(err or _out, _MAX_ERROR_CHARS)}")
    return stage


# tsc 输出的错误行：src/App.tsx(12,5): error TS2322: Type 'string' is not assignable…
_TSC_ERR_RE = re.compile(
    r"^(?P<file>[^(]+)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+(?P<code>TS\d+):\s*(?P<msg>.+)$",
    re.MULTILINE,
)

# Windows 盘符绝对路径（C:/x 或 C:\x，已统一成正斜杠）
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:/")


def _find_tsc() -> list[str] | None:
    """只用全局 tsc；绝不执行项目目录里的 node_modules/.bin。

    项目目录属于用户可写区：``node_modules/typescript/bin/tsc`` 或
    ``.bin/tsc`` 都可以被上传内容替换成任意脚本，等于把用户输入当代码执行。
    因此这里只接受镜像/宿主机预装的全局 ``tsc``；没有就跳过类型检查，
    宁可少一个检查项，也不在用户可写目录里执行可执行文件。
    """
    global_tsc = shutil.which("tsc")
    if global_tsc:
        return [global_tsc]
    return None


def _pick_ts_config(project_root: Path) -> Path | None:
    for name in ("tsconfig.json", "jsconfig.json"):
        candidate = project_root / name
        if candidate.is_file():
            return candidate
    return None


async def _typecheck_ts(
    project_root: Path, timeout: int
) -> tuple[StageResult, list[str], str]:
    """TS 项目跑 `tsc --noEmit`。

    只做 `node --check` 是假阳性来源：.ts 文件本身根本进不了 `node --check`，
    而类型错误（少传参数、字段名写错）在运行时才炸。这里补上真正的类型检查。

    返回 (stage, 出错文件, 降级原因)。降级原因非空时表示"没做成"，不能算通过。

    为什么在**原始项目目录**跑而不是沙箱副本：tsc 需要按 node_modules 解析
    模块，副本里没有依赖目录（复制 node_modules 会到几百 MB）。`--noEmit`
    保证不产出任何文件，不污染项目目录。
    """
    config = _pick_ts_config(project_root)
    if config is None:
        return StageResult("typecheck", True, skipped="没有 tsconfig.json，跳过类型检查"), [], ""

    if not (project_root / "node_modules").is_dir():
        return (
            StageResult(
                "typecheck", True,
                skipped="项目未安装依赖（node_modules 缺失），类型检查跳过",
            ),
            [],
            "未安装依赖，没做类型检查",
        )

    tsc = _find_tsc()
    if tsc is None:
        return (
            StageResult("typecheck", True, skipped="未找到 tsc，类型检查跳过"),
            [],
            "未安装 TypeScript，没做类型检查",
        )

    # 类型检查同样执行的是用户可写目录里的脚本，必须限资源。
    code, out, err = await _run_cmd(
        [*tsc, "--noEmit", "--pretty", "false", "-p", config.name],
        cwd=project_root,
        timeout=timeout,
        limited=True,
    )
    text = (out or "") + "\n" + (err or "")

    if "TS6304" in text or "may not disable emit" in text:
        return (
            StageResult(
                "typecheck", True,
                skipped="tsconfig 开启了 composite，跳过 noEmit 类型检查",
            ),
            [],
            "tsconfig 为 composite，没做类型检查",
        )

    errors: list[str] = []
    broken: list[str] = []
    seen: set[tuple[str, str]] = set()
    for match in _TSC_ERR_RE.finditer(text):
        raw = match.group("file").replace("\\", "/").strip()
        # tsc 输出的是相对项目根的路径或绝对路径，统一成相对路径再判断归属
        # Windows 盘符路径（C:/x.ts）与 UNC 路径在 POSIX 上不是绝对路径，
        # Path.is_absolute() 为 False，会被当成"项目内的相对路径"混进 broken。
        # 这类路径不可能落在 POSIX 项目根里，直接跳过。
        if _DRIVE_PATH_RE.match(raw) or raw.startswith("//"):
            continue
        probe = Path(raw)
        try:
            resolved = probe.resolve() if probe.is_absolute() else (project_root / probe).resolve()
            rel = resolved.relative_to(project_root.resolve()).as_posix()
        except (ValueError, OSError):
            continue
        if "node_modules" in rel:
            continue  # 依赖内部的类型错误不是生成代码的问题
        key = (rel, match.group("code"))
        if key in seen:
            continue
        seen.add(key)
        errors.append(
            f"{rel}:{match.group('line')} {match.group('code')}: "
            f"{_truncate(match.group('msg'), 300)}"
        )
        if rel not in broken:
            broken.append(rel)

    if code == 0 and not errors:
        return StageResult("typecheck", True), [], ""

    if not errors:
        # tsc 非零退出但没解析出结构化错误（配置错误、内存不足等）
        return (
            StageResult(
                "typecheck", False,
                errors=[f"tsc 退出码 {code}: {_truncate(text, 800)}"],
            ),
            [],
            "",
        )

    return StageResult("typecheck", False, errors=errors[:10]), broken, ""


async def verify_project(
    project_dir: Path | str,
    *,
    language: str = "",
    entry_points: list[str] | None = None,
    allow_run: bool | None = None,
    timeout: int | None = None,
) -> SandboxResult:
    """对项目目录做编译 + 导入 + 测试 + （可选）启动验证。

    任何异常都收敛成"验证未通过 + 原因"，绝不向外抛：验证是后置副作用，
    不能因为它把已经跑完的任务判成崩溃。
    """
    started = time.monotonic()
    root_src = Path(project_dir)
    if not root_src.is_dir():
        result = SandboxResult(
            ok=True, language=language or "unknown",
            stages=[StageResult("compile", True, skipped="项目目录不存在")],
        )
        # 什么都没验证 → 必须记入 degraded，否则上层会把它写成"编译验证通过"
        result.degraded.append("项目目录不存在，未做编译验证")
        return result

    files = _iter_rel_paths(root_src)
    lang = (language or "").lower() or _guess_language(files)
    if lang in ("py",):
        lang = "python"
    if lang in ("js", "jsx"):
        lang = "javascript"
    if lang in ("ts", "tsx"):
        lang = "typescript"

    result = SandboxResult(ok=True, language=lang)
    if not settings.sandbox_enabled:
        result.stages.append(StageResult("compile", True, skipped="沙箱验证已关闭"))
        # "关掉验证"和"验证通过"是两件事：不记 degraded，项目页会写着
        # "编译验证通过"——一个从来没跑过的结论。
        result.degraded.append("沙箱验证已关闭，未做编译验证")
        return result
    if lang not in ("python", "javascript", "typescript"):
        result.stages.append(
            StageResult("compile", True, skipped=f"暂不支持 {lang} 的编译验证")
        )
        # Java/Go/C++/未知语言：一个字都没编译过。以前这里 ok=True 且不标 degraded，
        # 项目直接被判成 ready + "编译验证通过"，和上一轮修掉的 TS 假阳性是同一类错。
        result.degraded.append(f"暂不支持 {lang} 的编译验证")
        result.duration_ms = int((time.monotonic() - started) * 1000)
        return result

    total_timeout = max(20, int(timeout or settings.sandbox_timeout))
    tmp_dir = Path(tempfile.mkdtemp(prefix="iacp_sandbox_"))
    try:
        copied = _copy_tree_for_sandbox(root_src, tmp_dir)
        if copied == 0:
            result.stages.append(StageResult("compile", True, skipped="项目为空"))
            result.degraded.append("项目目录为空，未做编译验证")
            return result

        if lang == "python":
            compile_stage = await _compile_python(tmp_dir, total_timeout)
            broken = [
                w.split(":", 1)[1] for w in compile_stage.warnings if w.startswith("__broken__:")
            ]
            compile_stage.warnings = [
                w for w in compile_stage.warnings if not w.startswith("__broken__:")
            ]
            # compileall 的路径可能是绝对路径或 ./ 开头，统一转回项目相对路径
            rel_broken = [_relativize(path, tmp_dir) for path in broken]
            result.broken_files.extend(rel_broken)
            result.stages.append(compile_stage)
            # compileall 真跑过了（无论成败），这就是一次真实编译
            result.verified = True

            if compile_stage.ok:
                # 静态导入检查：不执行生成代码，但能判出"内部模块缺失"
                static_stage, static_broken = _static_import_check(tmp_dir)
                result.stages.append(static_stage)
                result.broken_files.extend(static_broken)

                # 真正跑生成的测试：这是"代码能 import"与"功能正确"之间
                # 唯一可自动化的证据。测试失败会进入 broken_files，触发修复轮。
                # 没有测试文件时不新增阶段，保持"编译验证通过"的原口径。
                test_files = _find_python_tests(tmp_dir)

                # 宿主路径补装依赖：带第三方库的项目不再因为主机没装包而
                # 把 import/测试全部降级；装不上则明确标注"未完整验证"。
                should_run = settings.sandbox_run_enabled if allow_run is None else allow_run
                entries = _pick_entries(tmp_dir, entry_points)
                needs_deps = (
                    (settings.sandbox_test_enabled and bool(test_files))
                    or settings.sandbox_import_exec
                    or (should_run and bool(entries))
                )
                deps_stage: StageResult | None = None
                deps_dir = ""
                if settings.sandbox_install_deps and needs_deps:
                    deps_stage, deps_dir = await _install_host_deps(
                        tmp_dir,
                        max(20, min(settings.sandbox_install_timeout, total_timeout)),
                    )
                    if deps_stage is not None:
                        result.stages.append(deps_stage)
                deps_ok = deps_stage is None or (
                    deps_stage.ok
                    and not deps_stage.skipped
                    and not deps_stage.degraded
                )
                if not deps_ok:
                    result.degraded.append(
                        "依赖未就绪，跳过 import/测试/启动验证（环境问题，不判代码 broken）"
                    )

                if settings.sandbox_test_enabled and static_stage.ok and test_files and deps_ok:
                    test_stage, test_broken = await _run_python_tests(
                        tmp_dir,
                        test_files,
                        max(10, min(settings.sandbox_test_timeout, total_timeout)),
                        deps_dir=deps_dir,
                    )
                    result.stages.append(test_stage)
                    result.broken_files.extend(test_broken)

                # 真实执行导入是可选加强项（会跑模块顶层代码），默认关闭
                if settings.sandbox_import_exec and static_stage.ok and deps_ok:
                    for entry in _pick_entries(tmp_dir, entry_points):
                        stage = await _import_entry(
                            tmp_dir, entry, min(45, total_timeout), deps_dir=deps_dir
                        )
                        result.stages.append(stage)
                        if not stage.ok:
                            result.broken_files.append(entry)

                if should_run and entries and deps_ok:
                    for entry in entries[:1]:
                        stage = await _run_probe(
                            tmp_dir, entry, max(3, settings.sandbox_run_timeout),
                            deps_dir=deps_dir,
                        )
                        result.stages.append(stage)
                        if not stage.ok:
                            result.broken_files.append(entry)
                elif should_run and entries and not deps_ok:
                    result.degraded.append("依赖未就绪，未做启动验证")
                else:
                    # "没跑过"必须说出来。默认配置下 RUN 是关的，以前这里什么都不记，
                    # 项目页就写着"编译验证通过"，用户以为"能起来"已经验过了。
                    service_file = _find_service_file(tmp_dir, entries)
                    if service_file:
                        result.degraded.append(
                            "未做启动验证（SANDBOX_RUN_ENABLED=false）："
                            f"{service_file} 看起来是要长期运行的服务，但这一轮只编译过，"
                            "没有真正启动过"
                        )
                    elif should_run:
                        result.degraded.append(
                            "开启启动验证但未找到可识别的入口文件（main.py/app.py…）"
                        )
        elif lang == "typescript":
            # TS：先做真正的类型检查（只有它才能发现"少传参数/字段写错"）
            ts_stage, ts_broken, degraded = await _typecheck_ts(root_src, total_timeout)
            result.stages.append(ts_stage)
            result.broken_files.extend(ts_broken)
            if degraded:
                result.degraded.append(degraded)
            else:
                result.verified = True
            # JS 文件仍然过一遍 node --check（tsc 不管 .js 的语法细节由 node 兜底）
            js_stage = await _compile_node(tmp_dir, total_timeout)
            if not js_stage.skipped or js_stage.errors:
                result.stages.append(js_stage)
                if not js_stage.ok:
                    result.broken_files.extend(
                        e.split(":", 1)[0] for e in js_stage.errors if ":" in e
                    )

            if (
                settings.sandbox_test_enabled
                and ts_stage.ok
                and js_stage.ok
                and _find_node_tests(root_src)
            ):
                test_stage, test_broken = await _run_node_tests(
                    root_src,
                    max(10, min(settings.sandbox_test_timeout, total_timeout)),
                )
                result.stages.append(test_stage)
                result.broken_files.extend(test_broken)

            # 启动验证：tsc --noEmit 通过不等于 express 服务能起来。
            # 在原始目录启动（沙箱副本跳过了 node_modules，无法 require 依赖）。
            should_run = settings.sandbox_run_enabled if allow_run is None else allow_run
            node_code, _, _ = await _run_cmd(
                ["node", "--version"], cwd=root_src, timeout=15
            )
            node_available = node_code == 0
            entry, note = _find_js_entry(root_src)
            if should_run:
                if not node_available:
                    result.degraded.append("环境缺少 node，未做启动验证")
                elif not entry:
                    result.degraded.append("未找到可启动的 JS 入口，未做启动验证")
                elif note == "ts-source":
                    result.degraded.append(
                        "入口是 .ts 源文件，node 无法直接启动（需先编译），未做启动验证"
                    )
                else:
                    stage = await _run_node_probe(
                        root_src, entry, max(3, settings.sandbox_run_timeout)
                    )
                    result.stages.append(stage)
                    if not stage.ok:
                        result.broken_files.append(entry)
            elif node_available:
                service = _js_service_file(root_src)
                if service:
                    result.degraded.append(
                        f"未做启动验证（SANDBOX_RUN_ENABLED=false）：{service} "
                        "看起来是要长期运行的服务，但这一轮只编译过"
                    )
        else:
            stage = await _compile_node(tmp_dir, total_timeout)
            result.stages.append(stage)
            if not stage.skipped:
                result.verified = True
            if not stage.ok:
                result.broken_files.extend(
                    e.split(":", 1)[0] for e in stage.errors if ":" in e
                )
            if (
                settings.sandbox_test_enabled
                and stage.ok
                and _find_node_tests(root_src)
            ):
                test_stage, test_broken = await _run_node_tests(
                    root_src,
                    max(10, min(settings.sandbox_test_timeout, total_timeout)),
                )
                result.stages.append(test_stage)
                result.broken_files.extend(test_broken)
    except Exception as exc:  # 验证自身出错不能影响任务
        logger.warning(f"[Sandbox] 验证异常（按未通过处理）: {exc}")
        result.stages.append(StageResult("compile", False, errors=[f"验证过程异常: {exc}"]))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    result.ok = all(s.ok for s in result.stages)
    # 各阶段自报的"没验到"原因统一收进 result.degraded：只要有一处没真验，
    # 结论就不能是"编译验证通过"。
    for stage in result.stages:
        if stage.degraded and stage.degraded not in result.degraded:
            result.degraded.append(stage.degraded)
    result.broken_files = list(dict.fromkeys(f for f in result.broken_files if f))
    result.duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        f"[Sandbox] {lang} 验证 {'通过' if result.ok else '未通过'} "
        f"({result.duration_ms}ms, {len(result.stages)} 个阶段)"
    )
    return result
