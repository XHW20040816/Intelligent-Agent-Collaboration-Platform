"""项目级代码索引：文件规划渲染、契约摘要、导入解析。

片段拼接与项目级生成的分界点就在这里：

1. 下游节点必须看到上游**完整契约**（类名、函数签名、导入路径），否则各写各的，
   拼在一起必然 import 不到、签名对不上；
2. 预算不够时降级为**签名摘要**，而不是把文件截断到半个函数——半截函数比没有更坏，
   模型会照着残缺代码猜接口；
3. 依赖清单（requirements.txt / package.json）由多个节点分别产出时必须合并，
   否则后一个节点会把前一个节点的依赖整段覆盖掉。
"""
from __future__ import annotations

import ast
import json
import posixpath
import re

# 依赖清单类文件：多节点产出要合并，不能覆盖
DEPENDENCY_FILES = frozenset({
    "requirements.txt",
    "package.json",
    "pyproject.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "cargo.toml",
    "gemfile",
})

# 单个签名摘要的上限，避免一个超大类的签名吃光预算
MAX_SIGNATURE_CHARS = 1200

# 判定"这是函数/类型定义行"的关键字（非 Python 语言的兜底提取）
_DEF_PREFIXES = (
    "def ", "async def ", "class ", "function ", "export function",
    "export class", "export interface", "export type", "export const",
    "interface ", "struct ", "enum ", "trait ", "impl ", "fn ", "func ",
    "public ", "private ", "protected ", "type ",
)


def normalize_rel_path(path: str) -> str:
    """规范化项目内相对路径：统一 `/`、去掉 `./` 前缀、拒绝穿越与绝对路径。

    模型经常给出 `./src/main.py`、`src\\main.py`、甚至 `/etc/passwd`。
    写盘前必须收敛成同一种形态，否则"同一个文件"会被当成两个（冲突检测失效），
    或者直接写到项目目录外面去。
    """
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        return ""  # 绝对路径一律拒绝
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return ""  # 路径穿越
    return "/".join(parts)


def is_dependency_file(path: str) -> bool:
    return posixpath.basename(normalize_rel_path(path)).lower() in DEPENDENCY_FILES


# ─── 契约摘要 ────────────────────────────────────────────────────────


def _annotation(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - 极端 AST 形态
        return "..."


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    line = doc.strip().splitlines()[0].strip() if doc.strip() else ""
    return line[:80]


def _format_args(args: ast.arguments, drop_self: bool = False) -> str:
    names: list[str] = []
    positional = list(args.posonlyargs) + list(args.args)
    if drop_self and positional:
        positional = positional[1:]
    for arg in positional:
        text = arg.arg
        if arg.annotation is not None:
            text += f": {_annotation(arg.annotation)}"
        names.append(text)
    if args.vararg:
        names.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        names.append("*")
    for arg in args.kwonlyargs:
        text = arg.arg
        if arg.annotation is not None:
            text += f": {_annotation(arg.annotation)}"
        names.append(text)
    if args.kwarg:
        names.append("**" + args.kwarg.arg)
    return ", ".join(names)


def _func_line(node: ast.AST, indent: str) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = _format_args(node.args, drop_self=bool(indent))
    ret = _annotation(getattr(node, "returns", None))
    line = f"{indent}{prefix} {node.name}({args})" + (f" -> {ret}" if ret else "") + ":"
    doc = _first_doc_line(node)
    return f"{line}\n{indent}    \"\"\"{doc}\"\"\"" if doc else line


def _python_signatures(source: str) -> str | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    out: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(_func_line(node, ""))
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(_annotation(b) for b in node.bases)
            out.append(f"class {node.name}({bases}):" if bases else f"class {node.name}:")
            doc = _first_doc_line(node)
            if doc:
                out.append(f"    \"\"\"{doc}\"\"\"")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append(_func_line(sub, "    "))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            try:
                out.append(ast.unparse(node))
            except Exception:  # pragma: no cover
                continue
        elif isinstance(node, ast.Assign):
            # 模块级常量往往是被其它模块 import 的契约（如 DEFAULT_LIMIT）
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    out.append(f"{target.id} = ...")
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id.isupper():
                out.append(f"{node.target.id}: {_annotation(node.annotation)}")
    return "\n".join(out)


def _regex_signatures(source: str) -> str:
    out: list[str] = []
    for line in source.splitlines():
        s = line.strip()
        if not s or s.startswith(("//", "#", "/*", "*", "--")):
            continue
        if s.startswith(_DEF_PREFIXES):
            out.append(s[:160])
    return "\n".join(out)


def extract_signatures(source: str, language: str = "python") -> str:
    """提取模块的对外契约：类型定义、函数/方法签名、导出与 import。

    刻意不含函数体：项目级生成需要的是"有哪些接口、参数是什么"，不是实现细节。
    这样即使上游文件有 5000 行，契约摘要也只有几十行，能放进预算。
    """
    lang = (language or "python").lower()
    if lang in ("python", "py"):
        sig = _python_signatures(source)
        if sig is not None:
            return sig[:MAX_SIGNATURE_CHARS]
    return _regex_signatures(source)[:MAX_SIGNATURE_CHARS]


# ─── 导入解析 ────────────────────────────────────────────────────────

_JS_IMPORT_RE = re.compile(r"""(?:from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\))""")
_GO_IMPORT_RE = re.compile(r"""^\s*"([\w./-]+)"\s*$""")


def parse_imports(source: str, language: str = "python") -> list[str]:
    """提取文件依赖的模块名（用于判断哪些上游文件必须给全文）。"""
    lang = (language or "python").lower()
    if lang in ("python", "py"):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []
        found: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                # 相对导入（from .models import X）保留点号，后面按包内解析
                if node.module:
                    found.append("." * (node.level or 0) + node.module)
                elif node.level:
                    found.extend("." * node.level + alias.name for alias in node.names)
        return found
    found = [a or b for a, b in _JS_IMPORT_RE.findall(source or "")]
    if lang in ("go", "golang"):
        found += [m.group(1) for m in (_GO_IMPORT_RE.match(line) for line in (source or "").splitlines()) if m]
    return found


def module_to_candidates(module: str, language: str = "python") -> list[str]:
    """把模块名映射成可能的文件路径候选。

    `app.api.users` → `app/api/users.py` / `app/api/users/__init__.py`
    相对导入 `..models` 无法静态还原绝对位置，这里只做尽力而为。
    """
    mod = (module or "").lstrip(".")
    if not mod:
        return []
    base = mod.replace(".", "/")
    if language.lower() in ("python", "py"):
        return [f"{base}.py", f"{base}/__init__.py"]
    return [f"{base}.ts", f"{base}.tsx", f"{base}.js", f"{base}/index.ts", f"{base}/index.js"]


def resolve_import(module: str, known_paths: set[str], language: str = "python") -> str | None:
    for cand in module_to_candidates(module, language):
        if cand in known_paths:
            return cand
    return None


# ─── 语法校验 ────────────────────────────────────────────────────────


def syntax_error(path: str, content: str) -> str | None:
    """返回语法错误描述，None 表示通过。

    只对能可靠判断的格式做检查：Python 用 AST，JSON 用 json。其它语言不猜，
    避免把正常代码误判成坏文件（误报会让整个节点被判失败）。
    """
    lower = posixpath.basename(path).lower()
    if lower.endswith((".py", ".pyi")):
        try:
            ast.parse(content)
        except SyntaxError as e:
            return f"line {e.lineno}: {e.msg}"
        return None
    if lower.endswith(".json"):
        try:
            json.loads(content)
        except json.JSONDecodeError as e:
            return f"line {e.lineno}: {e.msg}"
        return None
    return None


# ─── 上下文渲染 ──────────────────────────────────────────────────────

_FILE_HEADER = "=== {path} ==="
_FILE_HEADER_EXISTING = "=== {path}（现有文件，在其基础上修改，保留其它模块用到的接口）==="
_SIG_HEADER = "=== {path}（接口摘要，正文超预算已省略）==="


def _fit_signature(sig: str, avail: int) -> str:
    """把签名摘要裁到剩余预算内（按行裁，不会留下半行代码）。

    签名本身是逐行的契约（一行一个 def/class），裁到某一行结束是安全的；
    这也是不能用"截断代码正文"的原因——代码截断会留下语法不完整的半截实现。
    """
    if avail <= 0:
        return ""
    lines: list[str] = []
    used = 0
    dropped = 0
    for line in sig.splitlines():
        if used + len(line) + 1 > avail:
            dropped += 1
            continue
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    if dropped:
        lines.append(f"...（其余 {dropped} 个符号已省略）")
    return "\n".join(lines)


def _relevance(path: str, own_files: list[str], agent_type: str) -> int:
    """文件对当前节点的相关性，决定预算分配顺序。

    - 依赖清单最高：缺一个依赖整项目跑不起来；
    - 测试节点需要看到全部代码（要写断言）；
    - 与待写文件同目录/同包的文件优先（大概率要 import 它们）；
    - 其它排最后。
    """
    if is_dependency_file(path):
        return 5
    if agent_type == "test_agent":
        return 4
    own_dirs = {posixpath.dirname(p) for p in own_files}
    if own_dirs and posixpath.dirname(path) in own_dirs:
        return 3
    if posixpath.dirname(path) == "":
        return 2  # 根目录文件（main.py / README）通常是被引用的入口
    return 1


def build_project_context(
    *,
    own_files: list[str],
    dep_files: dict[str, tuple[str, str]],
    existing_files: dict[str, str],
    text_outputs: list[tuple[str, str]],
    language: str = "python",
    entry_points: list[str] | None = None,
    file_tree: list[str] | None = None,
    existing_paths: list[str] | None = None,
    agent_type: str = "code_agent",
    budget: int = 8000,
) -> str:
    """渲染下发给代码节点的项目上下文。

    dep_files: 上游产出 {path: (content, 来源节点描述)}
    existing_files: 项目目录里已有的同路径文件（重写时给现状，便于增量修改）
    existing_paths: 项目目录里已有、但本次不重写的文件（只列路径）
    text_outputs: 非文件类上游产物（计划/审查/文档），按短文本注入
    """
    if not dep_files and not existing_files and not text_outputs and not own_files:
        return "无"

    sections: list[str] = []

    # ── 1. 项目规划（便宜且信息密度高，永远放在最前面）──
    plan_lines = [f"项目语言：{language or 'unknown'}"]
    if entry_points:
        plan_lines.append("可运行入口：" + "、".join(entry_points))
    if file_tree:
        plan_lines.append("本次要生成的文件：" + "、".join(file_tree))
    if existing_paths:
        plan_lines.append("项目目录中已存在的文件（可直接 import，不要重复实现）："
                          + "、".join(existing_paths))
    if own_files:
        plan_lines.append("本节点必须输出以下文件：" + "、".join(own_files))
        plan_lines.append(
            "其它文件已在别处生成，只能 import 使用：不要重复定义其中的类/函数/常量，"
            "按下面给出的真实签名调用。"
        )
    sections.append("【项目规划】\n" + "\n".join(plan_lines))

    # ── 2. 文件内容：按相关性排序，全文优先，放不下退化为签名摘要 ──
    ordered: list[tuple[int, str, str, str]] = []
    for path, (content, origin) in dep_files.items():
        if path in existing_files:
            continue  # 上游新版本优先
        ordered.append((_relevance(path, own_files, agent_type), path, content, origin))
    for path, content in existing_files.items():
        # 已存在版本的相关性略低于上游新产物，但不低于普通文件
        ordered.append((_relevance(path, own_files, agent_type), path, content, "项目已有文件"))
    ordered.sort(key=lambda item: (-item[0], item[1]))

    plan_len = len(sections[0])
    remaining = max(400, budget - plan_len)

    file_parts: list[str] = []
    omitted = 0
    summarized = 0
    for _, path, content, origin in ordered:
        is_existing = origin == "项目已有文件"
        header = (_FILE_HEADER_EXISTING if is_existing else _FILE_HEADER).format(path=path)
        full_block = f"{header}\n{content}"
        if len(full_block) <= remaining:
            file_parts.append(full_block)
            remaining -= len(full_block)
            continue
        # 全文放不下 → 用签名摘要（绝不放半截代码）
        sig = extract_signatures(content, language)
        sig_header = _SIG_HEADER.format(path=path)
        body = _fit_signature(sig, remaining - len(sig_header) - 2) if sig else ""
        if body:
            block = f"{sig_header}\n{body}"
            file_parts.append(block)
            remaining -= len(block)
            summarized += 1
        else:
            omitted += 1

    if file_parts:
        sections.append("【相关源码】\n" + "\n\n".join(file_parts))

    # ── 3. 非文件类产物（计划/审查/文档）──
    for label, text in text_outputs:
        if not text:
            continue
        cap = min(1500, remaining)
        if cap < 120:
            omitted += 1
            continue
        piece = text if len(text) <= cap else text[:cap] + "……（已截断）"
        sections.append(f"【{label}】\n{piece}")
        remaining -= len(piece)

    if omitted or summarized:
        note = []
        if summarized:
            note.append(f"{summarized} 个文件正文超预算，已改为接口摘要")
        if omitted:
            note.append(f"{omitted} 处产物因超出上下文预算未注入")
        sections.append("（" + "；".join(note) + "）")

    return "\n\n".join(sections)
