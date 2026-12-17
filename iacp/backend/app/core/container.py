"""容器级隔离层（可选）：让生成代码在 Docker 容器内执行。

主机上的 Job Object / rlimit 只能限制 CPU、内存、进程数并保证杀得干净，
**不隔离网络，也不隔离文件系统**——生成代码可以连外网、可以写遍用户目录。
这里用 Docker 补上这两块：

- 网络：`--network none`，容器内没有任何网络接口（除 loopback）；
- 文件系统：代码在 `docker build` 时打包进镜像，运行时**不挂载任何宿主目录**，
  容器内写盘只影响自己的可写层（`--rm` 退出即销毁），宿主机不受影响；
- 资源：`--memory` / `--cpus` / `--pids-limit` 由容器运行时强制。

模式（SANDBOX_DOCKER_ISOLATION）：
- on  ：容器不可用 / 镜像构建失败时拒绝执行生成代码（fail-closed）；
- auto：尽力而为，拿不到容器就回退主机进程限制，并如实记 degraded；
- off ：不用容器（默认行为与之前一致）。

镜像按「Dockerfile 内容 + 项目文件清单哈希」打标签：依赖与代码都没变时
直接复用上次构建，验证一版项目只构建一次。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from loguru import logger

from app.config import settings
from app.core.observability import log_swallowed

READY_TTL = 60
BUILD_FAIL_TTL = 300

_ready_cache: tuple[float, bool] = (0.0, False)
_build_fail_cache: dict[str, tuple[float, str]] = {}

ISOLATION_REFUSAL_MARK = "[SANDBOX_ISOLATION_UNAVAILABLE]"


def isolation_mode() -> str:
    """归一化隔离模式：off / auto / on（无法识别的值按 off 处理）。"""
    return (settings.sandbox_docker_isolation or "off").strip().lower()


def _docker_bin() -> str:
    return shutil.which("docker") or "docker"


async def _docker_cmd(args: list[str], timeout: int) -> tuple[int, str, str]:
    """跑一条 docker 命令。docker 是受信任的宿主工具，用完整环境变量。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            _docker_bin(), *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except (FileNotFoundError, OSError) as exc:
        return 127, "", f"docker 无法启动: {exc}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception as exc:
            log_swallowed(__name__, "_docker_cmd", exc, level="warning")
        return 124, "", f"docker 命令超时（>{timeout}s）"
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace"),
        err.decode("utf-8", errors="replace"),
    )


async def docker_ready(timeout: int = 12) -> bool:
    """Docker 守护进程是否可用（结果缓存 60s，避免每次验证都探测一遍）。"""
    global _ready_cache
    now = time.monotonic()
    if now - _ready_cache[0] < READY_TTL:
        return _ready_cache[1]
    code, _out, _err = await _docker_cmd(
        ["info", "--format", "{{.ServerVersion}}"], timeout=timeout
    )
    ok = code == 0
    _ready_cache = (now, ok)
    if not ok:
        logger.debug(f"[Container] Docker 不可用: {_truncate_err(_err)}")
    return ok


def _truncate_err(text: str, limit: int = 300) -> str:
    return " ".join((text or "").split())[:limit]


def _dockerfile_for(language: str, root: Path) -> str | None:
    """按语言生成 Dockerfile。缺 package.json 的 node 项目返回 None。"""
    if language == "python":
        base = settings.sandbox_docker_python_image
        if (root / "requirements.txt").is_file():
            # pip 失败不拦构建：缺依赖的错误由 import/run 阶段如实报告，
            # 这与主机上"没装依赖就跑"的行为一致。
            # --only-binary=:all: 禁止在构建阶段执行用户项目的 setup.py（RCE）；
            # 恶意 index-url 即使指向外部，也拿不到可执行的 sdist。
            return (
                f"FROM {base}\n"
                "WORKDIR /work\n"
                "COPY requirements.txt ./\n"
                "RUN pip install --no-cache-dir --only-binary=:all: "
                "-r requirements.txt || true\n"
                # 测试运行器由基础镜像提供（deploy/sandbox/Dockerfile.python-base
                # 已烘入 pytest）；这里的联网安装只是"基础镜像被人换回上游镜像"
                # 时的兜底。先探再装：有 pytest 就不碰网络，离线构建不会被
                # pip 的重试拖成超时。
                "RUN python -c 'import pytest' 2>/dev/null "
                "|| pip install --no-cache-dir --only-binary=:all: pytest || true\n"
                "COPY . .\n"
            )
        return (
            f"FROM {base}\n"
            "WORKDIR /work\n"
            # 同上：pytest 来自基础镜像，联网安装仅作兜底。
            "RUN python -c 'import pytest' 2>/dev/null "
            "|| pip install --no-cache-dir --only-binary=:all: pytest || true\n"
            "COPY . .\n"
        )
    if language in ("javascript", "typescript"):
        if not (root / "package.json").is_file():
            return None
        base = settings.sandbox_docker_node_image
        return (
            f"FROM {base}\n"
            "WORKDIR /work\n"
            "COPY package.json ./\n"
            "COPY package-lock.json* ./\n"
            "RUN if [ -f package-lock.json ]; then "
            "(npm ci --omit=dev --ignore-scripts --no-audit --no-fund "
            "|| npm install --omit=dev --ignore-scripts --no-audit --no-fund); "
            "else npm install --omit=dev --ignore-scripts --no-audit --no-fund; fi\n"
            "COPY . .\n"
        )
    return None


def _content_fingerprint(root: Path) -> str:
    """项目文件内容指纹：代码或依赖变了 tag 就变，保证不会复用旧镜像。

    必须哈希完整文件，不能只读前 64KB：否则只改文件尾部就能复用旧镜像，
    验证对象和实际代码不一致。文件数量也不截断，避免大量文件时漏掉变更。
    """
    h = hashlib.sha256()
    for base, dirs, names in _walk(root):
        dirs.sort()
        for name in sorted(names):
            path = base / name
            rel = str(path.relative_to(root)).replace("\\", "/")
            h.update(rel.encode("utf-8", errors="replace"))
            try:
                with path.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
            except OSError:
                continue
    return h.hexdigest()[:16]


def _walk(root: Path):
    skip = {
        ".git", "__pycache__", "node_modules", "venv", ".venv", "env",
        ".idea", ".vscode", "dist", "build", ".pytest_cache", ".iacp",
    }
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip]
        yield Path(base), dirs, names


def _requirement_line_reason(line: str) -> str:
    """requirements.txt 单行是否把安装源指向任意位置；是则返回该片段。"""
    text = (line or "").strip()
    if not text or text.startswith("#"):
        return ""
    # 选项行（-i / --index-url / --extra-index-url / -r / -e …）都能改写安装源
    if text.startswith("-"):
        return text.split(None, 1)[0]
    lowered = text.lower()
    for token in ("://", "git+", "file:"):
        if token in lowered:
            return text[:60]
    # 本地路径依赖（相对/绝对/家目录）
    if text.startswith(("/", "./", "../", "~", "\\")):
        return text[:60]
    return ""


def _dependency_manifest_reason(language: str, root: Path) -> str:
    """检查依赖清单是否把安装源指向任意远程/本地位置。

    ``docker build`` 阶段有网络且以镜像内 root 运行，构建输入却是用户上传的
    依赖清单：只要允许 ``--extra-index-url`` / ``git+`` / 本地路径，上传者就能
    让构建容器去打内网或云元数据地址。这里只接受"包名 + 版本"的普通声明，
    真正的依赖下载仍走公共注册表。
    """
    if language == "python":
        req_path = root / "requirements.txt"
        if not req_path.is_file():
            return ""
        try:
            lines = req_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        for line in lines:
            bad = _requirement_line_reason(line)
            if bad:
                return f"requirements.txt 含不允许的安装源声明: {bad}"
        return ""

    if language in ("javascript", "typescript"):
        pkg_path = root / "package.json"
        if not pkg_path.is_file():
            return ""
        try:
            data = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return ""
        if not isinstance(data, dict):
            return ""
        for field in ("dependencies", "devDependencies", "optionalDependencies"):
            deps = data.get(field)
            if not isinstance(deps, dict):
                continue
            for name, spec in deps.items():
                spec_text = str(spec or "").strip().lower()
                if "://" in spec_text or spec_text.startswith(
                    (
                        "git+", "git:", "file:", "link:", "workspace:", "npm:",
                        "/", "./", "../", "~",
                    )
                ):
                    return (
                        f"package.json 的 {field}.{name} 指向非注册表来源: {spec}"
                    )
        return ""
    return ""


async def ensure_image(
    language: str, context: Path, build_timeout: int
) -> tuple[str | None, str]:
    """确保项目镜像存在，返回 (tag, 失败原因)。tag 为 None 表示拿不到。"""
    if not await docker_ready():
        return None, "Docker 不可用"
    manifest_reason = _dependency_manifest_reason(language, context)
    if manifest_reason:
        logger.warning(f"[Container] 拒绝构建：{manifest_reason}")
        return None, manifest_reason
    dockerfile = _dockerfile_for(language, context)
    if dockerfile is None:
        return None, f"{language} 项目缺少依赖清单，无法构建容器镜像"

    # sha1 只用作内容指纹（镜像 tag），不承担任何安全语义；显式
    # usedforsecurity=False 让静态扫描不把它误判成"用弱哈希做安全校验"。
    tag = "iacp-sbx:" + hashlib.sha1(
        (dockerfile + _content_fingerprint(context)).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()[:16]

    fail = _build_fail_cache.get(tag)
    if fail and time.monotonic() - fail[0] < BUILD_FAIL_TTL:
        return None, fail[1]

    code, _out, _err = await _docker_cmd(["image", "inspect", tag, "--quiet"], timeout=15)
    if code == 0:
        return tag, ""

    # docker build：Dockerfile 从 stdin 传入，构建上下文就是项目目录
    proc = await asyncio.create_subprocess_exec(
        _docker_bin(), "build", "--quiet", "-t", tag, "-f", "-", str(context),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(dockerfile.encode("utf-8")), timeout=build_timeout
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception as exc:
            log_swallowed(__name__, "ensure_image", exc, level="warning")
        note = f"镜像构建超时（>{build_timeout}s）"
        _build_fail_cache[tag] = (time.monotonic(), note)
        return None, note
    except OSError as exc:
        note = f"docker build 启动失败: {exc}"
        _build_fail_cache[tag] = (time.monotonic(), note)
        return None, note

    if proc.returncode != 0:
        err_text = err.decode("utf-8", "replace") if isinstance(err, bytes) else (err or "")
        out_text = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
        note = _truncate_err(err_text + "\n" + out_text, 200)
        _build_fail_cache[tag] = (time.monotonic(), note)
        logger.warning(f"[Container] 镜像 {tag} 构建失败: {note}")
        return None, f"镜像构建失败: {note}"

    logger.info(f"[Container] 项目镜像 {tag} 构建完成")
    return tag, ""


async def run_in_container(
    tag: str,
    args: list[str],
    timeout: int,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """在容器里跑生成代码。无网络、不挂载宿主目录、资源由容器运行时限制。"""
    name = f"iacp-sbx-{uuid.uuid4().hex[:10]}"
    # 这是传给 docker 的 tmpfs 挂载参数（容器内 /tmp），不是 Python 临时目录。
    # 单独提出来：写在多行 list 里时 bandit 会把 `# nosec` 摊到整段 15 行上，
    # 每行刷一条 "nosec ... but no failed test"，把真正的告警埋掉。
    tmpfs_arg = "/tmp:rw,noexec,nosuid,size=64m"  # nosec B108 - docker --tmpfs 参数
    cmd = [
        "run", "--rm", "--name", name,
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--memory", f"{max(64, settings.sandbox_memory_mb)}m",
        "--cpus", str(max(0.5, settings.sandbox_docker_cpus)),
        "--pids-limit", str(max(8, settings.sandbox_max_processes)),
        "--tmpfs", tmpfs_arg,
        "-w", "/work",
        "-e", "IACP_SANDBOX=1",
        "-e", "PYTHONUNBUFFERED=1",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
    ]
    for key, value in (env_extra or {}).items():
        if key.startswith(("PYTHON", "NODE", "IACP")):
            cmd += ["-e", f"{key}={value}"]
    cmd += [tag, *args]

    code, out, err = await _docker_cmd(cmd, timeout=timeout)
    if code == 124:
        # 超时被杀的是 docker CLI，容器本体还活着，必须显式删掉
        await _docker_cmd(["rm", "-f", name], timeout=15)
        return 124, out, err
    return code, out, err
