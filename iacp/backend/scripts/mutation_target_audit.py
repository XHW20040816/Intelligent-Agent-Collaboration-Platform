# 变异测试专用目标（mutmut target）。
#
# mutmut 2.4.4 的 paths_to_mutate 只有文件粒度、没有函数级过滤；若直接指向
# app/core/audit.py 会把 record/list_logs 等函数一并变异，且 mutmut 需要就地
# 改写并还原目标文件。因此这里放一份与 app/core/audit.py::build_changes
# 逐字一致的函数副本作为变异对象：
#   - tests/test_build_changes_copy_sync.py 会断言本文件函数源码与真实实现
#     完全一致（防止副本漂移）；
#   - mutmut 会临时改写本文件并逐个变异体还原，正常退出后内容不变；
#   - 若 .mutmut-cache 与副本不一致，删除 backend/.mutmut-cache 后重跑即可。
# 请勿手工编辑下方函数体：先改 app/core/audit.py，再把 build_changes 原样复制过来。
from __future__ import annotations


def build_changes(before: dict | None, after: dict | None, fields: list[str] | None = None,
                  redact: set[str] | None = None) -> dict:
    """字段级前后值 diff；敏感字段只记录“已变更”，不落明文。"""
    before = before or {}
    after = after or {}
    redacted = redact or set()
    keys = fields if fields is not None else sorted(set(before) | set(after))
    changes: dict[str, dict] = {}
    for key in keys:
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if key in redacted:
            changes[key] = {"before": "***" if old else "", "after": "***" if new else "", "redacted": True}
        else:
            changes[key] = {"before": old, "after": new}
    return changes
