from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_admin, require_permission, require_user
from app.core.permissions import permissions_for_role
from app.schemas.team import UserTeamUpdate
from app.schemas.user import NotificationEmailUpdate, UserRoleUpdate, UserStatusUpdate
from app.services import auth_service, team_service, user_service

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me")
async def get_me(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_user),
):
    """当前用户与生效权限（前端菜单按此渲染，避免前后端各维护一份）。

    team_id 用于知识共享弹窗：没有团队的用户不能把条目设为团队可见。
    """
    from app.models.user import User

    row = await db.get(User, user.get("id"))
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "role": user.get("role"),
        "team_id": getattr(row, "team_id", None),
        "org_id": getattr(row, "org_id", None),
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
    q: str = Query("", description="按用户名/昵称/邮箱模糊搜索"),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("user:manage")),
):
    """管理员/业务管理员查看用户列表。"""
    return await user_service.list_users(db, page, page_size, q)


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
    actor: dict = Depends(require_permission("user:manage")),
):
    """启用/禁用用户。"""
    return await user_service.update_user_status(
        db, user_id, data.status, actor_role=str(actor.get("role") or "")
    )


@router.put("/{user_id}/role")
async def update_user_role(
    user_id: str,
    data: UserRoleUpdate,
    db: AsyncSession = Depends(get_db),
    actor: dict = Depends(require_admin),
):
    """仅系统管理员可分配角色，避免 user:manage 持有者自提权。"""
    if user_id == actor.get("id"):
        raise HTTPException(status_code=400, detail="不能修改自己的角色")
    return await user_service.update_user_role(db, user_id, data.role)


@router.put("/{user_id}/team")
async def update_user_team(
    user_id: str,
    data: UserTeamUpdate,
    db: AsyncSession = Depends(get_db),
    actor: dict = Depends(require_permission("user:manage")),
):
    """分配/移出团队（知识条目的 team 可见性按团队判定）。

    与角色分配同一条约束：不能改自己。团队归属直接决定能读哪些"团队可见"
    的知识，允许自改等于给 user:manage 持有者一条自助放开知识范围的路
    （加入目标团队即可读），绕过了"共享需要所有者主动开放"的设计。
    """
    if user_id == actor.get("id"):
        raise HTTPException(status_code=400, detail="不能修改自己的团队")
    return await team_service.assign_user_team(db, user_id, data.team_id)


@router.post("/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    """管理员重置密码，返回一次性临时密码。"""
    return await auth_service.reset_password(db, user_id)

