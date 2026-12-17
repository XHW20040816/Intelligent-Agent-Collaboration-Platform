"""`sandbox` 的 constants 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import re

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


_SERVICE_FRAME_RE = re.compile(
    r"FastAPI\(|Flask\(|Starlette\(|Sanic\(|Quart\(|"
    r"express\(\)|fastify\(\)|createServer\(|new Koa\(|@nestjs",
    re.MULTILINE,
)


_PORT_IN_USE_RE = re.compile(
    r"Address already in use|Errno 98|Errno 10048|EADDRINUSE|WinError 10048",
    re.IGNORECASE,
)


# 容器镜像构建上下文的拷贝：与 _copy_tree_for_sandbox 的区别是保留 dist/build
# ——Node 项目的可执行入口（dist/index.js 等）常在里面，漏掉会让容器内的
# 启动探测"找不到入口"，把好项目误判成启动失败。
_CONTAINER_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", "venv", ".venv", "env",
    ".idea", ".vscode", ".pytest_cache", ".mypy_cache", ".iacp", ".sandbox_deps",
}


# 子进程允许继承的环境变量白名单。刻意**不**包含 DATABASE_URL、OPENAI_API_KEY、
# JWT_SECRET_KEY、REDIS_URL、AGENT_TOKEN 之类的东西：生成代码即使被执行，
# 也拿不到项目密钥。PATH 是跑 python/node 的必需品，其余是 Windows 下
# 子进程启动与临时目录所需的最小集合。
_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "LANG", "LC_ALL", "HOME", "USERPROFILE",
)


# Node/V8 启动时会为指针压缩 cage 预留数 GB 虚拟地址空间（只是保留，不提交）。
# 用 RLIMIT_AS=512MB 去限制 node 会直接
# "Fatal process OOM in Failed to reserve virtual memory for CodeRange" 退出，
# 在 Linux 上所有 JS/TS 项目的编译与类型检查都会被判失败（Windows 的 Job
# Object 限制的是提交内存，不受影响，所以本地测不出来）。
# 因此 node 系命令不设地址空间上限，改用 --max-old-space-size 限制堆；
# CPU 时间、进程数与执行超时限制保持不变。
_NODE_BINARIES = frozenset({"node", "nodejs", "npx", "npm", "tsc", "ts-node"})


# node 系命令的进程/线程数下限。Linux 的 RLIMIT_NPROC 数的是**同一 uid 下的线程总数**，
# 不是单个子进程的配额：默认 16 时 node 在 libuv 线程池创建阶段就
# "Assertion failed: (0) == (uv_thread_create(...))" 崩溃（退出码 -6），
# 表现成"TS 项目类型检查一律失败"，而 Windows 的 Job Object 不数线程，本地测不出来。
# 512 仍能拦住 fork 炸弹量级的爆发，也不影响 node 正常起线程。
_NODE_NPROC_FLOOR = 512


_COMPILE_ERR_RE = re.compile(r"\*\*\* Error compiling '([^']+)'", re.MULTILINE)


_PY_TEST_FILE_RE = re.compile(r"(^|/)(test_[^/]+|[^/]+_test)\.py$")


_PYTEST_SUMMARY_RE = re.compile(
    r"=+\s*([^=\n]*(?:passed|failed|error|skipped)[^=\n]*)\s*=+", re.IGNORECASE
)


_PYTEST_FAILED_RE = re.compile(r"^\s*(?:FAILED|ERROR)\s+([^\s:]+)", re.MULTILINE)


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


_NODE_TEST_FILE_RE = re.compile(
    r"\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$", re.IGNORECASE
)


# 子进程被信号打死（returncode < 0）或 node/V8 自己 abort 时，输出里是运行时
# 崩溃堆栈，不是"用户代码有语法错误"。这类失败必须记 degraded：CI 上曾把
# node 的 `uv_thread_create` abort 归因成 `fake_tsc.js` 语法错误，看着像学生的
# 代码问题，实际是沙箱限制配错——环境问题伪装成代码问题是这个模块最坏的失效方式。
_CRASH_MARKERS = (
    "Assertion failed",
    "Fatal process OOM",
    "Native stack trace",
    "Trace/breakpoint trap",
)


_TSC_ERR_RE = re.compile(
    r"^(?P<file>[^(]+)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+(?P<code>TS\d+):\s*(?P<msg>.+)$",
    re.MULTILINE,
)


_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:/")
