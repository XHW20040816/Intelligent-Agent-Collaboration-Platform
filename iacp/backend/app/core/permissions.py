"""角色-权限矩阵与路径规则（配置化，避免权限硬编码在中间件里）。

角色：
- admin      系统管理员，拥有全部权限（含用户、角色管理）；
- ops_admin  运维管理员：Agent / 技能 / 配置 / 审计 / 消息，不管用户；
- biz_admin  业务管理员：用户 / 知识库 / 审计 / 消息，不管 Agent 与配置；
- user       普通用户，仅本人数据。

新增权限点只需改 ROLE_PERMISSIONS 与 PERMISSION_RULES，不动中间件分支。
"""
from __future__ import annotations

import re

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "admin": {"*"},
    "ops_admin": {
        "agent:manage", "config:manage", "message:read",
        "audit:read", "knowledge:manage", "intent:manage",
    },
    "biz_admin": {
        "user:manage", "knowledge:manage", "message:read", "audit:read",
        "intent:manage",
    },
    "user": set(),
}

ALL_ROLES = tuple(ROLE_PERMISSIONS)
ASSIGNABLE_ROLES = ("user", "biz_admin", "ops_admin")

# 运行期角色表（数据库可覆盖/新增），进程内缓存，写入后立即刷新
_CUSTOM_ROLES: dict[str, set[str]] = {}
_CUSTOM_LABELS: dict[str, str] = {}


def apply_custom_roles(items: list[dict]) -> None:
    _CUSTOM_ROLES.clear()
    _CUSTOM_LABELS.clear()
    for item in items:
        name = item.get("name")
        if not name or name in ROLE_PERMISSIONS:
            continue
        _CUSTOM_ROLES[name] = set(item.get("permissions") or [])
        _CUSTOM_LABELS[name] = item.get("label") or name


def upsert_custom_role(name: str, permissions: list[str], label: str = "") -> None:
    if name in ROLE_PERMISSIONS:
        raise ValueError("内置角色不可覆盖")
    _CUSTOM_ROLES[name] = set(permissions)
    _CUSTOM_LABELS[name] = label or name


def remove_custom_role(name: str) -> None:
    _CUSTOM_ROLES.pop(name, None)
    _CUSTOM_LABELS.pop(name, None)


def all_roles() -> list[dict]:
    result = [
        {"name": role, "label": role, "permissions": permissions_for_role(role), "builtin": True}
        for role in ROLE_PERMISSIONS
    ]
    result.extend(
        {
            "name": name,
            "label": _CUSTOM_LABELS.get(name, name),
            "permissions": sorted(perms),
            "builtin": False,
        }
        for name, perms in sorted(_CUSTOM_ROLES.items())
    )
    return result


def assignable_roles() -> tuple[str, ...]:
    return tuple(ASSIGNABLE_ROLES) + tuple(sorted(_CUSTOM_ROLES))


def _perms_of(role: str | None) -> set[str]:
    role = role or "user"
    if role in ROLE_PERMISSIONS:
        return ROLE_PERMISSIONS[role]
    return _CUSTOM_ROLES.get(role, set())


def permissions_for_role(role: str | None) -> list[str]:
    perms = _perms_of(role)
    if "*" in perms:
        # 展开为稳定排序的显式权限，便于前端与审计展示
        return ["*"] + sorted(ROLE_PERMISSIONS["ops_admin"] | ROLE_PERMISSIONS["biz_admin"] | {"user:manage"})
    return sorted(perms)


def has_permission(role: str | None, permission: str) -> bool:
    perms = _perms_of(role)
    return "*" in perms or permission in perms


def required_permission(path: str, method: str) -> str | None:
    """按路径与方法返回所需权限；None 表示登录即可。

    优先匹配数据库路径规则（最长前缀），未命中回退内置常量规则。
    """
    # 单个智能体的修改/删除是"本人数据"操作：不在这里要求 agent:manage，
    # 否则普通用户能创建自己的私有智能体却无法编辑或删除。路由内部的
    # _ensure_agent_access 会校验 owner_id，全局智能体仍只有管理员能改。
    if method in ("PUT", "PATCH", "DELETE") and re.fullmatch(
        r"/api/v1/agents/(?!mine/?$)[^/]+/?", path
    ):
        return None

    from app.services.permission_registry import dynamic_required_permission

    hit, perm = dynamic_required_permission(path, method)
    if hit:
        return perm
    return _builtin_required_permission(path, method)


def _builtin_required_permission(path: str, method: str) -> str | None:
    if method in ("GET", "HEAD", "OPTIONS"):
        if path.startswith("/api/v1/audit-logs"):
            return "audit:read"
        # /messages 由路由内部按 task owner 过滤：普通用户看自己的对话，
        # 管理员看全部。不再用 message:read 一刀切（此前普通用户 403、
        # 运维管理员却能翻看所有人对话）。
        if path.startswith("/api/v1/messages"):
            return None
        if path.startswith("/api/v1/users") and not path.startswith("/api/v1/users/me"):
            return "user:manage"
        return None

    if path.startswith("/api/v1/auth"):
        return None
    # 审计清理是不可逆操作，必须高于读取权限；否则审计员可在发现异常后
    # 用 audit:read 把证据删掉。
    if path.rstrip("/") == "/api/v1/audit-logs/purge":
        return "audit:purge"
    if path.startswith("/api/v1/users/me"):
        return None
    if path.startswith("/api/v1/users"):
        return "user:manage"
    if path.startswith("/api/v1/config"):
        return "config:manage"
    if path.startswith("/api/v1/agents/mine"):
        # 本人智能体：路由内部按 owner_id 校验，普通用户也能增删改自己的
        # 智能体并配置各自的模型/密钥，不需要 agent:manage。
        return None
    if path.startswith("/api/v1/agents"):
        return "agent:manage"
    if path.startswith("/api/v1/skills"):
        return "agent:manage"
    if path.startswith("/api/v1/knowledge/articles"):
        # 知识条目是"本人数据"：路由内部已按 owner 过滤（越权访问返回 404），
        # 这里再要求 knowledge:manage 会让普通用户连删自己的条目都 403，
        # 与接口文档写的"仅限自己的条目"直接矛盾。
        return None
    if path.startswith("/api/v1/knowledge") and not path.startswith("/api/v1/knowledge/organize"):
        return "knowledge:manage"
    if path.startswith("/api/v1/audit-logs"):
        return "audit:read"
    return None
