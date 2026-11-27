from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db, require_admin
from app.services import user_service
from app.schemas.user import UserStatusUpdate

router = APIRouter(prefix="/users", tags=["users"])


@router.get("")
async def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_admin),
):
    """管理员查看用户列表。"""
    return await user_service.list_users(db, page, page_size)


@router.get("/{user_id}")
async def get_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_admin),
):
    """管理员查看用户详情。"""
    return await user_service.get_user(db, user_id)


@router.put("/{user_id}/status")
async def update_user_status(
    user_id: str,
    data: UserStatusUpdate,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_admin),
):
    """管理员启用/禁用用户。"""
    return await user_service.update_user_status(db, user_id, data.status)
