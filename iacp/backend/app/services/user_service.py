"""用户服务 — 用户查询、创建、状态管理。"""
from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import iso_utc
from app.models.refresh_token import RefreshToken
from app.models.user import User


async def list_users(
    db: AsyncSession, page: int = 1, page_size: int = 20, q: str = ""
) -> dict:
    """分页查询用户列表；q 同时匹配用户名、昵称与邮箱。"""
    offset = (page - 1) * page_size
    stmt = select(User).order_by(User.created_at.desc())
    count_stmt = select(func.count(User.id))
    keyword = q.strip()
    if keyword:
        pattern = f"%{keyword}%"
        condition = or_(
            User.username.ilike(pattern),
            User.nickname.ilike(pattern),
            User.email.ilike(pattern),
        )
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)
    result = await db.execute(stmt.offset(offset).limit(page_size))
    users = result.scalars().all()

    count_result = await db.execute(count_stmt)
    total = count_result.scalar()

    return {
        "items": [
            {
                "id": u.id,
                "username": u.username,
                "nickname": u.nickname,
                "email": u.email,
                "role": u.role,
                "team_id": u.team_id,
                "org_id": u.org_id,
                "status": u.status,
                "created_at": iso_utc(u.created_at),
            }
            for u in users
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_user(db: AsyncSession, user_id: str) -> dict:
    """查询单个用户详情。"""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    return {
        "id": user.id,
        "username": user.username,
        "nickname": user.nickname,
        "email": user.email,
        "role": user.role,
        "team_id": user.team_id,
        "org_id": user.org_id,
        "status": user.status,
        "created_at": iso_utc(user.created_at),
        "updated_at": iso_utc(user.updated_at),
    }


async def update_notification_email(db: AsyncSession, user_id: str, email: str) -> dict:
    """设置当前用户的任务通知邮箱（空字符串 = 关闭）。"""
    from app.services.email_notifier import is_valid_email

    email = (email or "").strip()
    if email and not is_valid_email(email):
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    user.email = email
    await db.commit()
    await db.refresh(user)
    return {"id": user.id, "email": user.email}


async def update_user_status(
    db: AsyncSession, user_id: str, status: str, actor_role: str = "admin"
) -> dict:
    """启用或禁用用户。

    ``user:manage`` 同时被 biz_admin 与 admin 持有，而不同管理线之间没有隶属
    关系：若允许 biz_admin 停用 ops_admin，任一业务管理员就能把运维线整体打掉
    （横向 DoS）。因此停用 ops_admin 收口到系统管理员。
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="不能禁用管理员账户")
    if status == "disabled" and user.role == "ops_admin" and actor_role != "admin":
        raise HTTPException(status_code=403, detail="只有系统管理员可以禁用运维管理员")
    user.status = status
    if status == "disabled":
        # 禁用后立即撤销所有 refresh token，避免其继续续期
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked.is_(False))
            .values(revoked=True)
        )
    await db.commit()
    await db.refresh(user)
    return {
        "id": user.id,
        "nickname": user.nickname,
        "status": user.status,
    }


async def update_user_role(db: AsyncSession, user_id: str, role: str) -> dict:
    """调整角色（user / biz_admin / ops_admin）；系统管理员角色不可经此修改。"""
    from app.core.permissions import assignable_roles

    if role not in assignable_roles():
        raise HTTPException(status_code=400, detail="不支持的角色")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="不能修改系统管理员角色")
    user.role = role
    # 角色变化后旧 refresh token 仍带旧角色快照，必须失效，强制重新登录
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked.is_(False))
        .values(revoked=True)
    )
    await db.commit()
    await db.refresh(user)
    return {"id": user.id, "role": user.role, "status": user.status}
