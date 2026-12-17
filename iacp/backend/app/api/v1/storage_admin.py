"""存储管理接口：归档对象回收站与生命周期清理。

权限要求：config:manage。生产联调项（真实 OSS bucket 的生命周期规则）
在 setup_lifecycle_rule 中实现，本机验证走 fake 后端。
"""
from fastapi import APIRouter, Body, Depends, HTTPException

from app.api.deps import require_permission
from app.services.storage import (
    StorageError,
    build_storage,
    get_storage,
)

router = APIRouter(prefix="/admin/storage", tags=["storage-admin"])


@router.get("/trash")
async def list_trash(
    _: dict = Depends(require_permission("config:manage")),
):
    """列出回收站中的对象。"""
    return {"items": get_storage().list_trash()}


@router.post("/trash")
async def trash_object(
    data: dict = Body(...),
    _: dict = Depends(require_permission("config:manage")),
):
    """软删除归档对象：移入回收站，保留 storage_trash_retention_days 天。"""
    from app.config import settings

    key = str(data.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key 不能为空")
    try:
        return get_storage().delete(key, settings.storage_trash_retention_days)
    except StorageError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/restore")
async def restore_object(
    data: dict = Body(...),
    _: dict = Depends(require_permission("config:manage")),
):
    """从回收站恢复对象。"""
    key = str(data.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key 不能为空")
    try:
        return get_storage().restore(key)
    except StorageError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/purge")
async def purge_trash(
    _: dict = Depends(require_permission("config:manage")),
):
    """物理删除超过保留期的回收站对象。"""
    from app.config import settings

    return get_storage().purge_expired(settings.storage_trash_retention_days)


@router.post("/lifecycle")
async def setup_lifecycle(
    data: dict = Body(default={}),
    _: dict = Depends(require_permission("config:manage")),
):
    """为 trash/ 前缀配置生命周期规则（真实 OSS 为生产联调项）。"""
    raw_days = data.get("days", 7)
    if raw_days in (None, ""):
        raw_days = 7
    if isinstance(raw_days, bool):
        raise HTTPException(status_code=400, detail="days 必须是 1-3650 的整数")
    try:
        days = int(raw_days)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="days 必须是 1-3650 的整数") from exc
    if not (1 <= days <= 3650):
        raise HTTPException(status_code=400, detail="days 必须是 1-3650 的整数")
    return get_storage().setup_lifecycle_rule(days)


@router.get("/health")
async def storage_admin_health(
    _: dict = Depends(require_permission("config:manage")),
):
    """存储后端健康与当前配置（reset 后按 settings 重建）。"""
    storage = build_storage()
    return storage.health()
