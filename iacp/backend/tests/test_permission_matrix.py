"""鉴权矩阵自检：新增接口不能"默认只要求登录"。

背景：中间件按 `permissions.required_permission` 拦截，语义是"命中规则 →
要求对应权限；未命中 → 只要登录"。未命中的接口靠路由内的 `require_admin`
/ `require_permission(...)` 依赖或 owner 校验兜底。兜底一旦漏写，新接口
就等于对所有登录用户开放，且日志里没有任何痕迹。

这里把"未登记"变成可检测状态：写接口必须命中路径规则，或在函数签名里声明
权限依赖，否则用例失败——先做决定（登记规则 / 加依赖 / 明确本人数据），
再上线。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.core import permissions
from app.main import _audit_permission_matrix, app


def test_write_routes_have_explicit_permission_rule():
    unguarded = permissions.unguarded_write_routes(app.routes)
    assert unguarded == [], (
        "以下写接口既没登记权限规则，也没有 require_admin/require_permission 依赖，"
        "当前仅要求登录。请在 app/core/permissions.py 的 _builtin_rule 里登记，"
        f"或在路由上声明权限依赖：{unguarded}"
    )


def test_resolve_permission_distinguishes_login_only_from_unregistered():
    # 本人数据：显式登记为"登录即可"
    assert permissions.resolve_permission("/api/v1/tasks", "POST") == (True, None)
    assert permissions.resolve_permission("/api/v1/agents/mine", "POST") == (True, None)
    # 需要权限点的：命中且带权限值
    assert permissions.resolve_permission("/api/v1/users", "PUT") == (True, "user:manage")
    # 完全没登记：权限值同为 None，但命中标志是 False（自检据此报警）
    assert permissions.resolve_permission("/api/v1/new-resource", "POST") == (False, None)


def test_route_level_permission_dependency_is_detected():
    """带 require_permission 的路由即使没命中路径规则也算已保护。"""
    guarded = [
        route
        for route in app.routes
        if getattr(route, "path", "") == "/api/v1/admin/storage/trash"
    ]
    assert guarded, "存储管理路由缺失"
    assert permissions.resolve_permission("/api/v1/admin/storage/trash", "POST")[0] is False
    assert permissions._has_route_level_guard(guarded[0]) is True


def test_required_permission_keeps_login_only_semantics(monkeypatch):
    """重构后 required_permission 的行为不能变：未命中返回 None，不抛错。"""
    monkeypatch.setattr(
        "app.services.permission_registry.dynamic_required_permission",
        lambda path, method: (False, None),
    )
    assert permissions.required_permission("/api/v1/projects", "POST") is None
    assert permissions.required_permission("/api/v1/users", "PUT") == "user:manage"


def test_unguarded_synthetic_route_is_reported():
    """未登记且没有权限依赖的写接口要被列出来（自检的判据本身）。"""
    route = SimpleNamespace(path="/api/v1/new-resource", methods={"POST"}, dependant=None)
    assert permissions.unguarded_write_routes([route]) == ["POST /api/v1/new-resource"]

    # 非 /api 前缀、读方法、无 methods 的路由都不参与判定
    assert permissions.unguarded_write_routes(
        [
            SimpleNamespace(path="/docs", methods={"POST"}, dependant=None),
            SimpleNamespace(path="/api/v1/new-resource", methods={"GET"}, dependant=None),
            SimpleNamespace(path="/api/v1/new-resource", dependant=None),
        ]
    ) == []


def test_nested_permission_dependency_is_detected():
    """权限依赖可能挂在子依赖上：递归查找，不能只看第一层。"""
    guarded = SimpleNamespace(required_permission="config:manage")
    nested = SimpleNamespace(call=guarded, dependencies=[])
    outer = SimpleNamespace(call=None, dependencies=[nested])
    route = SimpleNamespace(
        path="/api/v1/new-resource",
        methods={"POST"},
        dependant=SimpleNamespace(dependencies=[outer]),
    )
    assert permissions._has_route_level_guard(route) is True
    assert permissions.unguarded_write_routes([route]) == []


def test_startup_audit_reports_and_degrades(monkeypatch):
    """启动自检：有漏登记要打 ERROR，自检自身异常只降级为警告。"""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.main.logger",
        SimpleNamespace(
            error=lambda msg: calls.append(("error", msg)),
            warning=lambda msg: calls.append(("warning", msg)),
        ),
    )

    _audit_permission_matrix()  # 当前路由表全覆盖：不产生日志
    assert calls == []

    monkeypatch.setattr(
        "app.core.permissions.unguarded_write_routes",
        lambda routes: ["POST /api/v1/leak"],
    )
    _audit_permission_matrix()
    assert calls[-1][0] == "error" and "/api/v1/leak" in calls[-1][1]

    monkeypatch.setattr(
        "app.core.permissions.unguarded_write_routes",
        lambda routes: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    _audit_permission_matrix()
    assert calls[-1][0] == "warning" and "boom" in calls[-1][1]
