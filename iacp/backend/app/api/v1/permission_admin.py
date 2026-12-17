"""权限点与路径规则的管理接口（权限模型动态化）。

权限要求：config:manage（系统配置管理）。
写操作会通过 Redis pubsub 通知各 worker 失效规则缓存。
"""
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.services import permission_registry

router = APIRouter(prefix="/admin", tags=["permission-admin"])


@router.get("/permissions")
async def list_permissions(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("config:manage")),
):
    """列出全部权限点（内置 seed + 运行期新增）。"""
    return {"items": await permission_registry.list_points(db)}


@router.post("/permissions")
async def upsert_permission(
    data: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("config:manage")),
):
    """新增或更新权限点。"""
    try:
        item = await permission_registry.upsert_point(
            db, data.get("key", ""), data.get("label", ""), data.get("resource", "")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from app.core import audit

    await audit.record(
        db, actor_id=user.get("id", ""), actor_name=user.get("username", ""),
        actor_role=user.get("role", ""), action="upsert permission point",
        target_type="permission_points", target_id=item["key"], detail=item,
    )
    return item


@router.delete("/permissions/{key}")
async def delete_permission(
    key: str,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("config:manage")),
):
    """删除权限点（内置角色持有的权限点仍由常量兜底）。"""
    deleted = await permission_registry.delete_point(db, key)
    if not deleted:
        raise HTTPException(status_code=404, detail="权限点不存在")
    return {"deleted": key}


@router.get("/path-rules")
async def list_path_rules(
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("config:manage")),
):
    """列出数据库路径规则（未命中时后端回退内置常量规则）。"""
    return {"items": await permission_registry.list_path_rules(db)}


@router.post("/path-rules")
async def upsert_path_rule(
    data: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("config:manage")),
):
    """新增或更新路径规则：prefix + method_scope + permission。"""
    try:
        item = await permission_registry.upsert_path_rule(
            db,
            str(data.get("id") or ""),
            data.get("prefix", ""),
            data.get("method_scope", "ALL"),
            data.get("permission", ""),
            bool(data.get("enabled", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return item


@router.delete("/path-rules/{rule_id}")
async def delete_path_rule(
    rule_id: str,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("config:manage")),
):
    deleted = await permission_registry.delete_path_rule(db, rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="规则不存在")
    return {"deleted": rule_id}
