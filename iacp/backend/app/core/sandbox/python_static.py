"""`sandbox` 的 python_static 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

from app.config import settings
from app.core import container
from app.core.process_limits import (
    has_limit_failure,
)

from . import constants, results, runtime, workspace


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
        match = constants._COMPILE_ERR_RE.search(chunk)
        if not match:
            continue
        path = match.group(1)
        body = chunk[match.end():].strip()
        # 取 File/line 与最后一行异常类型
        reason_lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        reason = " | ".join(reason_lines[:3])
        files.append(path)
        errors.append(f"{path}: {workspace._truncate(reason, constants._MAX_ERROR_CHARS)}")

    if not errors and text.strip():
        errors.append(workspace._truncate(text, 1200))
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


async def _compile_python(root: Path, timeout: int) -> results.StageResult:
    # -q 只报错；-f 强制重编译（否则可能命中旧的 pyc）。
    # 传 "." 而不是绝对路径：错误信息里就是相对项目根的路径，用户能直接对上文件。
    code, out, err = await runtime._run_cmd(
        [sys.executable, "-m", "compileall", "-q", "-f", "."],
        cwd=root,
        timeout=timeout,
    )
    if code == 127:
        return results.StageResult("compile", False, errors=[err])
    errors, files = _parse_compileall(err, out)
    # 错误信息里的路径去壳，避免在 API/前端暴露沙箱临时目录
    cleaned: list[str] = []
    for err in errors:
        text = err.replace(str(root), "").replace("\\", "/").replace("/./", "/").strip()
        while text.startswith("/"):
            text = text[1:]
        cleaned.append(text)
    stage = results.StageResult("compile", ok=(code == 0 and not errors), errors=cleaned)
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
            if name in constants._SKIP_DIRS or name.startswith("."):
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


def _static_import_check(root: Path) -> tuple[results.StageResult, list[str]]:
    """静态检查跨文件 import：只解析 AST，不执行任何生成代码。

    `from app.models import User` 而项目里只有 `models/user.py`，是生成代码最
    常见的"语法全对但跑不起来"。靠真实 `import` 入口模块来发现，代价是
    默认配置下就把 LLM 生成的顶层代码跑了一遍（连数据库、读环境变量）。AST
    解析能拿到同样的结论，而且零执行。
    """
    stage = results.StageResult("import", True)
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

    for rel in workspace._iter_rel_paths(root):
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


async def _import_entry(
    root: Path, entry: str, timeout: int, deps_dir: str = ""
) -> results.StageResult:
    """真实 import 入口模块（**会执行顶层代码**，仅在显式开启时使用）。

    `-E -s -B`：忽略 PYTHON* 环境变量、不加载用户 site-packages、不写 pyc。
    配合 `_sandbox_env` 的白名单环境，生成代码拿不到项目密钥。
    """
    module = _module_name_for(entry)
    if module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    if not module:
        return results.StageResult("import-exec", True, skipped="入口路径无效")

    # `-E` 会忽略 PYTHONPATH；宿主依赖目录改用 -c 显式插入 sys.path
    import_code = f"import {module}"
    if deps_dir:
        import_code = f"import sys; sys.path.insert(0, {deps_dir!r}); import {module}"
    code, out, err, iso_note = await runtime._execute_generated(
        root, "python",
        [sys.executable, "-E", "-s", "-B", "-c", import_code],
        ["python3", "-E", "-s", "-B", "-c", import_code],
        timeout,
    )
    text = (err or "") + "\n" + (out or "")
    stage = results.StageResult("import-exec", True)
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
        stage.errors.append(f"入口 {entry} 导入失败（内部模块缺失）: {workspace._truncate(text, 800)}")
        return stage

    if "SyntaxError" in text:
        stage.ok = False
        stage.errors.append(f"入口 {entry} 语法错误: {workspace._truncate(text, 800)}")
        return stage

    # 其它运行期异常（连不上 DB、缺环境变量…）不算编译失败，但要让人看见
    stage.warnings.append(f"入口 {entry} 导入时抛出异常: {workspace._truncate(text, 500)}")
    return stage
