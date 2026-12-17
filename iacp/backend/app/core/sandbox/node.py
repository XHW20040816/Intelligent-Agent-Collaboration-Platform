"""`sandbox` 的 node 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path

from app.config import settings
from app.core import container
from app.core.process_limits import (
    has_limit_failure,
)

from . import constants, results, runtime, workspace
from . import probe as probe_mod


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
    candidates.extend(constants._JS_ENTRY_CANDIDATES)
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
    if entry and not note and constants._JS_SERVICE_RE.search(probe_mod._read_entry_text(root, entry)):
        return entry
    scanned = 0
    for rel in workspace._iter_rel_paths(root):
        if not rel.endswith((".js", ".ts", ".mjs", ".cjs")):
            continue
        scanned += 1
        if scanned > 80:
            break
        if constants._JS_SERVICE_RE.search(probe_mod._read_entry_text(root, rel)):
            return rel
    return ""


async def _run_node_probe(root: Path, entry: str, timeout: int) -> results.StageResult:
    """真正启动 Node 入口，判据与 Python 侧一致。

    容器隔离模式下从不含 node_modules 的临时副本构建镜像（依赖由镜像里的
    npm 安装，不能用 host 的 Windows 依赖），代码打进镜像、运行时不挂载宿主
    目录；拿不到容器时回退 host 原始目录（那里有 node_modules）。
    """
    stage = results.StageResult("run", True)
    declares_service = bool(constants._JS_SERVICE_RE.search(probe_mod._read_entry_text(root, entry)))
    lang_for_image = (
        "typescript" if entry.endswith((".ts", ".tsx")) else "javascript"
    )

    build_ctx: Path | None = None
    iso_note = ""
    if container.isolation_mode() != "off":
        build_ctx = Path(tempfile.mkdtemp(prefix="iacp_node_ctx_"))
        workspace._copy_tree_for_container_ctx(root, build_ctx)

    try:
        code, out, err, iso_note = await runtime._execute_generated(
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
    if constants._PORT_IN_USE_RE.search(combined):
        stage.degraded = f"入口 {entry} 启动时端口被占用，未能完成启动验证"
        return stage
    if code != 0:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 启动后退出（code={code}）: {workspace._truncate(combined, 1500)}"
        )
        return stage
    if declares_service:
        stage.ok = False
        stage.errors.append(
            f"入口 {entry} 声明了服务监听，但进程在 {timeout}s 内直接退出"
            "（服务没有开始监听端口）"
        )
    return stage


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
        constants._NODE_TEST_FILE_RE.search(rel) or "/__tests__/" in f"/{rel}"
        for rel in workspace._iter_rel_paths(root)
    )


async def _run_node_tests(
    root: Path, timeout: int
) -> tuple[results.StageResult, list[str]]:
    """尽力运行前端测试；缺依赖/运行器时如实降级，不伪装成通过。"""
    stage = results.StageResult("test", True)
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

    code, out, err = await runtime._run_cmd(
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
        f"前端测试未通过（退出码 {code}）：{workspace._truncate(combined, 1500)}"
    )
    test_files = [
        rel for rel in workspace._iter_rel_paths(root) if constants._NODE_TEST_FILE_RE.search(rel)
    ]
    return stage, test_files[:5]


def _is_runtime_crash(code: int, text: str) -> bool:
    """子进程是否"异常死亡"（崩溃/被信号杀掉），而不是正常返回一个错误码。"""
    if code < 0:
        return True
    return any(marker in (text or "") for marker in constants._CRASH_MARKERS)


async def _compile_node(root: Path, timeout: int) -> results.StageResult:
    stage = results.StageResult("compile", True)
    js_files = [
        p for p in workspace._iter_rel_paths(root)
        if p.endswith((".js", ".mjs", ".cjs"))
    ]
    if not js_files:
        stage.skipped = "没有可直接检查的 JS 文件"
        return stage

    code, _out, err = await runtime._run_cmd(["node", "--version"], cwd=root, timeout=15)
    if code != 0:
        stage.skipped = "未安装 node，跳过 JS 语法检查"
        # 环境缺 node 不是代码的错，但也不能算"验证通过"
        stage.warnings.append(workspace._truncate(err, 300))
        # degraded 必须是可读文本：它会被收进项目结论，布尔值会显示成 "true"
        stage.degraded = "环境缺少 node，JS 语法检查未执行"
        return stage

    for rel in js_files[:80]:
        code, _out, err = await runtime._run_cmd(
            ["node", "--check", rel], cwd=root, timeout=20, limited=True
        )
        if code != 0:
            combined = (err or "") + (_out or "")
            if _is_runtime_crash(code, combined):
                # 进程崩了不代表这个文件有语法错误，记降级并把原始输出留证，不归因
                stage.warnings.append(workspace._truncate(combined, 300))
                stage.degraded = "JS 语法检查进程异常退出（运行时崩溃），结果不可用"
                break
            stage.ok = False
            stage.errors.append(f"{rel}: {workspace._truncate(err or _out, constants._MAX_ERROR_CHARS)}")
    return stage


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
) -> tuple[results.StageResult, list[str], str]:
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
        return results.StageResult("typecheck", True, skipped="没有 tsconfig.json，跳过类型检查"), [], ""

    if not (project_root / "node_modules").is_dir():
        return (
            results.StageResult(
                "typecheck", True,
                skipped="项目未安装依赖（node_modules 缺失），类型检查跳过",
            ),
            [],
            "未安装依赖，没做类型检查",
        )

    tsc = _find_tsc()
    if tsc is None:
        return (
            results.StageResult("typecheck", True, skipped="未找到 tsc，类型检查跳过"),
            [],
            "未安装 TypeScript，没做类型检查",
        )

    # 类型检查同样执行的是用户可写目录里的脚本，必须限资源。
    code, out, err = await runtime._run_cmd(
        [*tsc, "--noEmit", "--pretty", "false", "-p", config.name],
        cwd=project_root,
        timeout=timeout,
        limited=True,
    )
    text = (out or "") + "\n" + (err or "")

    if _is_runtime_crash(code, text):
        # 崩溃时 text 里是 V8 的原生堆栈，正则可能顺手匹配出"某文件(1,1): error"，
        # 于是把环境问题记成用户代码的错误。这里直接降级：没做成，不算通过。
        return (
            results.StageResult(
                "typecheck", True,
                warnings=[workspace._truncate(text, 500)],
                degraded="类型检查进程异常退出（运行时崩溃），结果不可用",
            ),
            [],
            "tsc 进程崩溃，没做成类型检查",
        )

    if "TS6304" in text or "may not disable emit" in text:
        return (
            results.StageResult(
                "typecheck", True,
                skipped="tsconfig 开启了 composite，跳过 noEmit 类型检查",
            ),
            [],
            "tsconfig 为 composite，没做类型检查",
        )

    errors: list[str] = []
    broken: list[str] = []
    seen: set[tuple[str, str]] = set()
    for match in constants._TSC_ERR_RE.finditer(text):
        raw = match.group("file").replace("\\", "/").strip()
        # tsc 输出的是相对项目根的路径或绝对路径，统一成相对路径再判断归属
        # Windows 盘符路径（C:/x.ts）与 UNC 路径在 POSIX 上不是绝对路径，
        # Path.is_absolute() 为 False，会被当成"项目内的相对路径"混进 broken。
        # 这类路径不可能落在 POSIX 项目根里，直接跳过。
        if constants._DRIVE_PATH_RE.match(raw) or raw.startswith("//"):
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
            f"{workspace._truncate(match.group('msg'), 300)}"
        )
        if rel not in broken:
            broken.append(rel)

    if code == 0 and not errors:
        return results.StageResult("typecheck", True), [], ""

    if not errors:
        # tsc 非零退出但没解析出结构化错误（配置错误、内存不足等）
        return (
            results.StageResult(
                "typecheck", False,
                errors=[f"tsc 退出码 {code}: {workspace._truncate(text, 800)}"],
            ),
            [],
            "",
        )

    return results.StageResult("typecheck", False, errors=errors[:10]), broken, ""
