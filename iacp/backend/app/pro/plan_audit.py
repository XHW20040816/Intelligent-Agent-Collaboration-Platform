# -*- coding: utf-8 -*-
"""项目级计划审计：检查文件树、归属、入口点与依赖闭包。

与“方案写得好不好”的语义评审不同，这里只检查**可拼装性**：每个文件有没有
负责人、入口点是否在清单里、依赖是否指向存在的节点、依赖图是否有环。它既可以
在规划阶段作为审计器使用，也可以在受控基准里注入缺陷，验证“审计—修复”回路。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def extract_project_spec(plan_text: str) -> dict[str, Any] | None:
    """从方案文本中提取 project_spec；没有则返回 None。

    优先取 ```json ... ``` 代码块里的 `project_spec` 字段；也接受直接以
    `file_tree` 为根的 JSON 对象。解析失败不抛异常，交给审计器报缺失。
    """
    for match in _FENCED_JSON.finditer(str(plan_text or "")):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            spec = obj.get("project_spec")
            if isinstance(spec, dict):
                return spec
            if "file_tree" in obj:
                return obj
    return None


def _issue(code: str, detail: str, severity: str = "error") -> dict[str, str]:
    return {"code": code, "detail": detail, "severity": severity}


def _find_cycle(subtasks: list[dict[str, Any]]) -> list[str] | None:
    """Kahn 拓扑排序；返回环上的节点（没有环则 None）。"""
    ids = [str(t.get("id")) for t in subtasks if t.get("id")]
    deps = {
        str(t.get("id")): [str(d) for d in (t.get("depends_on") or [])]
        for t in subtasks
        if t.get("id")
    }
    indegree = {node: 0 for node in ids}
    edges: dict[str, list[str]] = {node: [] for node in ids}
    for node, parents in deps.items():
        for parent in parents:
            if parent in indegree:
                edges[parent].append(node)
                indegree[node] += 1
    queue = [node for node in ids if indegree[node] == 0]
    seen = 0
    while queue:
        node = queue.pop(0)
        seen += 1
        for child in edges[node]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if seen == len(ids):
        return None
    return [node for node in ids if indegree[node] > 0]


def audit_project_plan(spec: dict[str, Any] | None) -> dict[str, Any]:
    """审计 project_spec，返回 passed/issues/stats。"""
    issues: list[dict[str, str]] = []
    if not isinstance(spec, dict):
        return {
            "passed": False,
            "issues": [_issue("project_spec_missing", "方案没有提供可解析的 project_spec")],
            "stats": {},
        }

    file_tree = spec.get("file_tree") or []
    entry_points = spec.get("entry_points") or []
    subtasks = spec.get("subtasks") or []

    if not isinstance(file_tree, list) or not file_tree:
        issues.append(_issue("empty_file_tree", "project_spec.file_tree 为空"))
        file_tree = []
    if not isinstance(entry_points, list) or not entry_points:
        issues.append(_issue("missing_entry_points", "project_spec.entry_points 为空"))
        entry_points = []
    if not isinstance(subtasks, list) or not subtasks:
        issues.append(_issue("missing_subtasks", "project_spec.subtasks 为空"))
        subtasks = []

    tree = {str(path) for path in file_tree}
    for entry in entry_points:
        if str(entry) not in tree:
            issues.append(
                _issue("entry_point_not_in_tree", f"入口点 {entry} 不在 file_tree 中")
            )

    owners: dict[str, list[str]] = {}
    subtask_ids: set[str] = set()
    all_files: set[str] = set()
    for index, task in enumerate(subtasks):
        if not isinstance(task, dict):
            issues.append(_issue("invalid_subtask", f"第 {index} 个子任务不是对象"))
            continue
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            issues.append(_issue("subtask_missing_id", f"第 {index} 个子任务缺少 id"))
            continue
        subtask_ids.add(task_id)
        files = task.get("files") or []
        if not isinstance(files, list) or not files:
            issues.append(_issue("subtask_no_files", f"子任务 {task_id} 没有文件归属"))
            files = []
        acceptance = task.get("acceptance") or []
        if not isinstance(acceptance, list) or not acceptance:
            issues.append(
                _issue("subtask_missing_acceptance", f"子任务 {task_id} 没有验收条件")
            )
        for path in files:
            path = str(path)
            all_files.add(path)
            owners.setdefault(path, []).append(task_id)
            if path not in tree:
                issues.append(
                    _issue("file_not_in_tree", f"文件 {path} 由 {task_id} 负责，但不在 file_tree 中")
                )

    for path, task_ids in owners.items():
        if len(task_ids) > 1:
            issues.append(
                _issue(
                    "duplicate_file_owner",
                    f"文件 {path} 同时由 {', '.join(task_ids)} 负责",
                )
            )
    for path in tree:
        if path not in owners:
            issues.append(_issue("unowned_file", f"文件 {path} 没有任何子任务负责"))
    for task in subtasks:
        if not isinstance(task, dict) or not task.get("id"):
            continue
        task_id = str(task["id"])
        for dep in task.get("depends_on") or []:
            if str(dep) not in subtask_ids:
                issues.append(
                    _issue("unknown_dependency", f"子任务 {task_id} 依赖不存在的 {dep}")
                )
    cycle = _find_cycle([t for t in subtasks if isinstance(t, dict)])
    if cycle:
        issues.append(_issue("dependency_cycle", f"依赖图存在环: {', '.join(cycle)}"))

    stats = {
        "files": len(tree),
        "owned_files": len(owners),
        "subtasks": len(subtasks),
        "entry_points": len(entry_points),
    }
    return {"passed": not issues, "issues": issues, "stats": stats}


def format_audit_issues(audit: dict[str, Any]) -> str:
    """把审计问题格式化成可回灌给规划者的阻断项文本。"""
    issues = audit.get("issues") or []
    if not issues:
        return "项目级审计通过，无阻断项。"
    lines = ["阻断项（项目级一致性）："]
    for item in issues:
        lines.append(f"- [{item.get('code')}] {item.get('detail')}")
    return "\n".join(lines)


def repair_project_plan(spec: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    """按审计问题做确定性问题修复（受控基准用，不调用模型）。

    修复顺序刻意与审计问题对应：补入口点 → 补验收 → 解决重复归属 →
    给孤儿文件找负责人 → 删除未知/成环依赖。真实编排里这一步由规划者
    根据审计意见重写；这里用一个可复现的参考修复器，避免把“修复能力”
    和“抽样随机性”混在一起。
    """
    repaired = copy.deepcopy(spec) if isinstance(spec, dict) else {}
    file_tree = repaired.get("file_tree")
    if not isinstance(file_tree, list):
        file_tree = []
    repaired["file_tree"] = [str(p) for p in file_tree]
    entry_points = repaired.get("entry_points")
    if not isinstance(entry_points, list):
        entry_points = []
    repaired["entry_points"] = [str(p) for p in entry_points]
    subtasks = repaired.get("subtasks")
    if not isinstance(subtasks, list):
        subtasks = []
    repaired["subtasks"] = subtasks

    for entry in repaired["entry_points"]:
        if entry not in repaired["file_tree"]:
            repaired["file_tree"].append(entry)

    for task in subtasks:
        if not isinstance(task, dict):
            continue
        task.setdefault("id", f"task-{len(subtasks)}")
        task.setdefault("files", [])
        task.setdefault("depends_on", [])
        if not task["files"]:
            task["files"] = [f"src/{task['id']}.py"]
        task["files"] = list(dict.fromkeys(str(p) for p in task["files"]))
        if not task.get("acceptance"):
            task["acceptance"] = [f"{task['id']} 的产物可导入并通过对应单元测试"]
        for path in task["files"]:
            if path not in repaired["file_tree"]:
                repaired["file_tree"].append(path)

    # 重复归属：保留第一个负责人，后面的子任务换到新文件，避免直接丢文件
    seen: dict[str, str] = {}
    for task in subtasks:
        if not isinstance(task, dict):
            continue
        kept: list[str] = []
        for path in task.get("files") or []:
            if path in seen and seen[path] != task["id"]:
                replacement = f"src/{task['id']}_{len(kept)}.py"
                kept.append(replacement)
                repaired["file_tree"].append(replacement)
            else:
                seen[path] = task["id"]
                kept.append(path)
        task["files"] = kept

    # 孤儿文件：挂到文件最多的子任务（没有则第一个）
    owner_files = {p for task in subtasks if isinstance(task, dict) for p in task.get("files") or []}
    orphans = [p for p in repaired["file_tree"] if p not in owner_files]
    if orphans and subtasks:
        target = max(
            (t for t in subtasks if isinstance(t, dict)),
            key=lambda t: len(t.get("files") or []),
            default=subtasks[0],
        )
        target.setdefault("files", []).extend(orphans)

    # 依赖修复：删未知依赖；删掉会成环的边
    ids = {str(t.get("id")) for t in subtasks if isinstance(t, dict)}
    for task in subtasks:
        if not isinstance(task, dict):
            continue
        deps = [str(d) for d in (task.get("depends_on") or []) if str(d) in ids]
        task["depends_on"] = deps
    for _ in range(len(subtasks) + 1):
        if not _find_cycle([t for t in subtasks if isinstance(t, dict)]):
            break
        for task in subtasks:
            if not isinstance(task, dict):
                continue
            if task.get("depends_on"):
                task["depends_on"].pop()
                break

    return repaired
