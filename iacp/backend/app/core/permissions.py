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
    """按路径与方法返回所需权限；None 表示登录即可。"""
    _, permission = resolve_permission(path, method)
    return permission


def resolve_permission(path: str, method: str) -> tuple[bool, str | None]:
    """返回 (是否显式登记, 所需权限)。

    ``required_permission`` 只关心权限值，会把"登记为登录即可"和"完全没登记"
    都表示成 None；启动自检需要区分这两者，所以单独暴露命中标志。

    未登记的路由不是"必然有漏洞"：写接口通常在函数签名里用
    ``Depends(require_admin)`` / ``Depends(require_permission(...))`` 兜底，
    或按 owner 过滤数据。但这类兜底一旦漏写，中间件层就只剩"登录即可"，
    所以启动时会用 ``unguarded_write_routes`` 把漏登记的写接口打成 ERROR。
    """
    # 单个智能体的修改/删除是"本人数据"操作：不在这里要求 agent:manage，
    # 否则普通用户能创建自己的私有智能体却无法编辑或删除。路由内部的
    # _ensure_agent_access 会校验 owner_id，全局智能体仍只有管理员能改。
    if method in ("PUT", "PATCH", "DELETE") and re.fullmatch(
        r"/api/v1/agents/(?!mine/?$)[^/]+/?", path
    ):
        return True, None

    from app.services.permission_registry import dynamic_required_permission

    hit, perm = dynamic_required_permission(path, method)
    if hit:
        return True, perm
    return _builtin_rule(path, method)


def _builtin_rule(path: str, method: str) -> tuple[bool, str | None]:
    """内置常量规则：返回 (是否显式登记, 所需权限)。

    读接口一律登记为"登录即可"：列表/详情都在路由内按 owner 过滤，权限
    矩阵不参与读取判定。写接口逐个前缀登记，落不到任何分支的返回 False，
    由启动自检负责暴露。
    """
    if method in ("GET", "HEAD", "OPTIONS"):
        if path.startswith("/api/v1/audit-logs"):
            return True, "audit:read"
        # /messages 由路由内部按 task owner 过滤：普通用户看自己的对话，
        # 管理员看全部。message:read 一刀切会让普通用户 403、运维管理员却能
        # 翻看所有人对话，故不用它。
        if path.startswith("/api/v1/messages"):
            return True, None
        if path.startswith("/api/v1/users") and not path.startswith("/api/v1/users/me"):
            return True, "user:manage"
        # 其余读接口：登录即可（路由内按 owner/ACL 过滤）
        return True, None

    if path.startswith("/api/v1/auth"):
        return True, None
    # 审计清理是不可逆操作，必须高于读取权限；否则审计员可在发现异常后
    # 用 audit:read 把证据删掉。
    if path.rstrip("/") == "/api/v1/audit-logs/purge":
        return True, "audit:purge"
    if path.startswith("/api/v1/users/me"):
        return True, None
    if path.startswith("/api/v1/users"):
        return True, "user:manage"
    if path.startswith("/api/v1/config"):
        return True, "config:manage"
    if path.startswith("/api/v1/agents/mine"):
        # 本人智能体：路由内部按 owner_id 校验，普通用户也能增删改自己的
        # 智能体并配置各自的模型/密钥，不需要 agent:manage。
        return True, None
    if path.startswith("/api/v1/agents") and "/runtime" in path:
        # 托管进程启停/查询同样是"本人数据"操作：路由内部校验 owner_id，
        # 与 /agents/mine 保持一致，普通用户可管理自己的托管服务。
        return True, None
    if path.startswith("/api/v1/agents"):
        return True, "agent:manage"
    if path.startswith("/api/v1/skills"):
        return True, "agent:manage"
    # 团队（部门）是知识共享的判定主体，与用户管理同一管理线（admin/biz_admin）
    if path.startswith("/api/v1/teams"):
        return True, "user:manage"
    # 组织（租户）是配额与成员归属的管理主体，同属用户管理线
    if path.startswith("/api/v1/organizations"):
        return True, "user:manage"
    if path.startswith("/api/v1/knowledge/articles"):
        # 知识条目是"本人数据"：路由内部已按 owner 过滤（越权访问返回 404），
        # 这里再要求 knowledge:manage 会让普通用户连删自己的条目都 403，
        # 与接口文档写的"仅限自己的条目"直接矛盾。
        return True, None
    if path.startswith("/api/v1/knowledge/organize"):
        # 整理只处理本人证据（knowledge_organize 内按 owner 过滤 + 提交额度）
        return True, None
    if path.startswith("/api/v1/knowledge") and not path.startswith("/api/v1/knowledge/organize"):
        return True, "knowledge:manage"
    if path.startswith("/api/v1/audit-logs"):
        return True, "audit:read"
    if path.startswith("/api/v1/ops"):
        # 运维面写入会改变系统行为（租户预算能卡住所有模型调用、告警评估会
        # 触发真实投递），因此必须高于普通登录用户；路由内 `_require_admin`
        # 还会再校验一次角色，中间件与路由双重保险。
        return True, "ops:manage"
    # 以下资源都是"本人数据"：路由内按 owner_id / 项目 ACL 校验，中间件层
    # 只要求登录。这里显式逐个登记（而不是靠兜底 return），是为了让新增资源
    # 必须做出选择：漏登记会被启动自检和 tests/test_permission_matrix.py 抓出来。
    for prefix in (
        "/api/v1/intents",
        "/api/v1/tasks",
        "/api/v1/executions",
        "/api/v1/projects",
        "/api/v1/uploads",
        "/api/v1/llm",
        "/api/v1/pro",
    ):
        if path.startswith(prefix):
            return True, None
    # 未登记：中间件层只剩"登录即可"，需要路由级权限依赖或 owner 校验兜底
    return False, None


# 写方法：漏登记规则的后果是"任意登录用户可调用"，因此单独自检
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _has_route_level_guard(route) -> bool:
    """路由是否在函数级声明了权限依赖（require_admin / require_permission）。"""
    stack = list(getattr(getattr(route, "dependant", None), "dependencies", None) or [])
    while stack:
        dependant = stack.pop()
        if getattr(getattr(dependant, "call", None), "required_permission", None):
            return True
        stack.extend(getattr(dependant, "dependencies", None) or [])
    return False


def unguarded_write_routes(routes) -> list[str]:
    """列出"既没命中路径规则、也没有路由级权限依赖"的写接口。

    这些接口当前只要求登录，完全靠函数体内的 owner 校验。启动时打印出来，
    CI 里由 tests/test_permission_matrix.py 断言为空，新增路由忘记登记
    鉴权规则会在测试阶段失败，而不是上线后静默对所有登录用户开放。
    """
    unguarded: list[str] = []
    for route in routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        methods = {str(m).upper() for m in (getattr(route, "methods", None) or set())}
        for method in sorted(methods & _WRITE_METHODS):
            if resolve_permission(path, method)[0]:
                continue
            if _has_route_level_guard(route):
                continue
            unguarded.append(f"{method} {path}")
    return unguarded
