"""项目清单：文件级规划、文件所有权、依赖清单合并、整体一致性校验。

为什么需要这一层：任务规划原本只有"节点描述"，没有"谁负责哪个文件"。
结果是每个代码节点各自决定文件名与接口——A 节点写 `models/user.py` 定义 `User`，
B 节点写 `api/users.py` 时按自己的想象 `from app.models import UserModel`，
两边都"语法正确"，拼起来却跑不起来。项目清单把文件归属变成规划的一部分。
"""
from __future__ import annotations

import json
import posixpath
import re

from app.core.code_index import (
    is_dependency_file,
    module_to_candidates,
    normalize_rel_path,
    parse_imports,
    syntax_error,
)

# requirements.txt 里允许出现但不需要去重的写法（注释/空行/选项）
_REQ_SKIP_RE = re.compile(r"^(#|$|--|-r |--index-url|--extra-index-url|-e )")


def normalize_project_spec(parsed: dict) -> dict:
    """把意图解析结果里的 project_spec 收敛成稳定结构。

    模型不一定听话：可能不给 project_spec，也可能把语言写在 constraints 里，
    还可能在子任务里写 `files` 却没写 file_tree。这里做合并与兜底，
    让下游拿到的永远是同一套字段。
    """
    parsed = parsed or {}
    raw = parsed.get("project_spec") if isinstance(parsed.get("project_spec"), dict) else {}
    constraints = parsed.get("constraints") if isinstance(parsed.get("constraints"), dict) else {}

    language = (raw.get("language") or constraints.get("language") or "python")
    language = str(language).strip().lower() or "python"
    framework = str(raw.get("framework") or constraints.get("framework") or "").strip()

    tree: list[str] = []
    for item in raw.get("file_tree") or []:
        if isinstance(item, str):
            path = normalize_rel_path(item)
            if path:
                tree.append(path)

    # 子任务声明的文件也并入清单：模型常常只写 files 不写 file_tree
    for st in parsed.get("subtasks") or []:
        if not isinstance(st, dict):
            continue
        for item in st.get("files") or []:
            if isinstance(item, str):
                path = normalize_rel_path(item)
                if path:
                    tree.append(path)

    deduped = list(dict.fromkeys(tree))

    entries = []
    for item in raw.get("entry_points") or []:
        if isinstance(item, str):
            path = normalize_rel_path(item)
            if path:
                entries.append(path)
    # 入口必须在文件清单里，否则"可运行"是假的
    for path in list(entries):
        if path not in deduped:
            deduped.append(path)

    return {
        "language": language,
        "framework": framework,
        "file_tree": deduped,
        "entry_points": list(dict.fromkeys(entries)),
        "layout": str(raw.get("layout") or "").strip(),
    }


def normalize_node_files(raw_files) -> list[str]:
    """规范化单个节点声明的文件列表。"""
    if not isinstance(raw_files, (list, tuple)):
        return []
    out = []
    for item in raw_files:
        if isinstance(item, str):
            path = normalize_rel_path(item)
            if path:
                out.append(path)
    return list(dict.fromkeys(out))


def file_owners(subtasks_def: list[dict]) -> dict[str, list[str]]:
    """path → 声明负责它的节点 ID 列表。

    多于一个节点就是规划冲突：两个节点各写一半，后写的会覆盖先写的。
    这类冲突在规划阶段就该被发现，而不是等到落盘时静默丢文件。
    """
    owners: dict[str, list[str]] = {}
    for st in subtasks_def or []:
        if not isinstance(st, dict):
            continue
        node_id = str(st.get("node_id") or "")
        for path in st.get("files") or []:
            path = normalize_rel_path(path) if isinstance(path, str) else ""
            if not path:
                continue
            bucket = owners.setdefault(path, [])
            if node_id not in bucket:
                bucket.append(node_id)
    return owners


def conflict_files(subtasks_def: list[dict]) -> dict[str, list[str]]:
    return {p: nodes for p, nodes in file_owners(subtasks_def).items() if len(nodes) > 1}


def undecided_files(project_spec: dict, subtasks_def: list[dict]) -> list[str]:
    """清单里有、但没有任何节点声明负责的文件 —— 没人写就永远不存在。"""
    owners = file_owners(subtasks_def)
    return [p for p in (project_spec or {}).get("file_tree", []) if p not in owners]


# ─── 依赖清单合并 ────────────────────────────────────────────────────


def merge_requirements(old: str, new: str) -> str:
    """requirements.txt 按行去重合并（忽略注释/空行/选项重复）。

    最后一个执行节点的产物会覆盖前面的，如果不合并，先写的 fastapi 就没了。
    """
    seen: set[str] = set()
    lines: list[str] = []
    for source in (old or "", new or ""):
        for line in source.splitlines():
            key = line.strip()
            if not key:
                continue
            if _REQ_SKIP_RE.match(key):
                if key not in seen:
                    seen.add(key)
                    lines.append(line.rstrip())
                continue
            # 包名大小写与 `-`/`_` 归一后比较，`PyJWT` 与 `pyjwt` 视为同一个
            norm = key.split(";")[0].split("==")[0].split(">=")[0].strip().lower().replace("_", "-")
            if norm in seen:
                continue
            seen.add(norm)
            lines.append(line.rstrip())
    return "\n".join(lines) + ("\n" if lines else "")


def _deep_merge(old: dict, new: dict) -> dict:
    """package.json 之类的深合并：字典逐层合并，标量以新值为准。"""
    merged = dict(old)
    for key, value in (new or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        elif isinstance(value, list) and isinstance(merged.get(key), list):
            union = list(merged[key])
            for item in value:
                if item not in union:
                    union.append(item)
            merged[key] = union
        else:
            merged[key] = value
    return merged


def merge_package_json(old: str, new: str) -> str:
    try:
        old_data = json.loads(old) if old.strip() else {}
        new_data = json.loads(new) if new.strip() else {}
    except json.JSONDecodeError:
        # 任一侧不是合法 JSON 时不要猜，保留新内容（至少语法校验会报出来）
        return new or old
    if not isinstance(old_data, dict) or not isinstance(new_data, dict):
        return new or old
    return json.dumps(_deep_merge(old_data, new_data), indent=2, ensure_ascii=False) + "\n"


def merge_dependency_file(path: str, old: str, new: str) -> str:
    """合并依赖清单；非依赖清单返回新内容（普通源码就是覆盖语义）。"""
    base = posixpath.basename(normalize_rel_path(path)).lower()
    if base == "requirements.txt":
        return merge_requirements(old, new)
    if base == "package.json":
        return merge_package_json(old, new)
    return new


# ─── 项目整体校验 ────────────────────────────────────────────────────


def _internal_packages(paths: set[str]) -> set[str]:
    """生成文件里真实存在的顶层目录名，用来区分"内部模块"与第三方包。"""
    tops: set[str] = set()
    for path in paths:
        first = path.split("/")[0]
        if "/" in path:
            tops.add(first)
        elif path.endswith(".py"):
            tops.add(path[:-3])
    return tops


def validate_project_files(
    files: dict[str, str],
    language: str = "python",
    entry_points: list[str] | None = None,
) -> dict:
    """项目级校验：单文件语法 + 跨文件 import + 入口文件是否真的产出。

    只把"确定是问题"的情况记为 error：内部包（生成文件里存在的顶层目录）
    被 import 却找不到对应文件。对 fastapi/requests 这类外部依赖不做判断，
    否则满屏误报，反而没人看。
    """
    paths = set(files)
    errors: list[str] = []
    warnings: list[str] = []

    for path, content in files.items():
        err = syntax_error(path, content)
        if err:
            errors.append(f"{path}: 语法错误 {err}")

    if (language or "python").lower() in ("python", "py"):
        internal = _internal_packages(paths)
        for path, content in files.items():
            if not path.endswith(".py"):
                continue
            for module in parse_imports(content, language):
                root = module.lstrip(".").split(".")[0]
                if not root or root not in internal:
                    continue  # 外部依赖（fastapi / sqlalchemy...）
                if any(cand in paths for cand in module_to_candidates(module, "python")):
                    continue
                errors.append(f"{path}: 引用了不存在的内部模块 `{module}`")

    for entry in entry_points or []:
        if entry not in paths:
            warnings.append(f"入口文件未生成: {entry}")

    return {
        "ok": not errors,
        "file_count": len(files),
        "errors": errors,
        "warnings": warnings,
    }
