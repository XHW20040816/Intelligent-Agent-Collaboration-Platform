from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission, require_user
from app.services import user_service
from app.schemas.user import UserRoleUpdate, UserStatusUpdate, NotificationEmailUpdate
from app.core.permissions import permissions_for_role

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me")
async def get_me(
    request: Request,
    user: dict = Depends(require_user),
):
    """当前用户与生效权限（前端菜单按此渲染，避免前后端各维护一份）。"""
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "role": user.get("role"),
        "permissions": permissions_for_role(user.get("role")),
    }


@router.put("/me/notification-email")
async def update_my_notification_email(
    data: NotificationEmailUpdate,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_user),
):
    """设置当前用户的任务终态通知邮箱（空字符串关闭）。"""
    return await user_service.update_notification_email(db, user["id"], data.email)


@router.get("")
async def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("user:manage")),
):
    """管理员/业务管理员查看用户列表。"""
    return await user_service.list_users(db, page, page_size)


@router.get("/{user_id}")
async def get_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("user:manage")),
):
    """管理员/业务管理员查看用户详情。"""
    return await user_service.get_user(db, user_id)


@router.put("/{user_id}/status")
async def update_user_status(
    user_id: str,
    data: UserStatusUpdate,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("user:manage")),
):
    """启用/禁用用户。"""
    return await user_service.update_user_status(db, user_id, data.status)


@router.put("/{user_id}/role")
async def update_user_role(
    user_id: str,
    data: UserRoleUpdate,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("user:manage")),
):
    """调整业务/运维管理员角色；系统管理员角色不可改。"""
    return await user_service.update_user_role(db, user_id, data.role)

