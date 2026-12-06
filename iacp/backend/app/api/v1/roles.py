from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_admin
from app.core import permissions
from app.core.role_sync import load_roles
from app.models.role import Role
from app.models.user import User

router = APIRouter(prefix="/roles", tags=["roles"])

_VALID_PERMISSIONS = {
    "agent:manage", "config:manage", "user:manage",
    "knowledge:manage", "message:read", "audit:read",
    # 审计清理是独立的高危权限点（permissions.py 里对 /audit-logs/purge
    # 单独要求 audit:purge）。不列在这里的话自定义角色永远授不出这个权限。
    "audit:purge",
    # 意图示例管理：前端 /intent-manage 菜单按它显示（App.tsx），后端没有
    # 对应端点校验。不列在这里会让自定义角色无法获得该菜单，与内置角色不一致。
    "intent:manage",
}


class RolePayload(BaseModel):
    name: str = Field(min_length=2, max_length=40, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = ""
    permissions: list[str]


@router.get("")
async def list_roles(_: dict = Depends(require_admin)):
    return {"items": permissions.all_roles(), "assignable": list(permissions.assignable_roles())}


@router.post("")
async def create_role(
    data: RolePayload,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    if data.name in permissions.ROLE_PERMISSIONS:
        raise HTTPException(400, "内置角色不可覆盖")
    unknown = set(data.permissions) - _VALID_PERMISSIONS
    if unknown:
        raise HTTPException(400, f"未知权限点: {sorted(unknown)}")
    if (await db.execute(select(Role).where(Role.name == data.name))).scalar_one_or_none():
        raise HTTPException(409, "角色已存在")
    role = Role(name=data.name, label=data.label, permissions=sorted(set(data.permissions)))
    db.add(role)
    await db.commit()
    await load_roles(db)
    from app.core.role_sync import publish_roles_changed

    await publish_roles_changed()
    return {"name": role.name, "label": role.label, "permissions": role.permissions}


@router.put("/{name}")
async def update_role(
    name: str,
    data: RolePayload,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    if name in permissions.ROLE_PERMISSIONS:
        raise HTTPException(400, "内置角色请在代码配置中调整")
    role = (await db.execute(select(Role).where(Role.name == name))).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在")
    unknown = set(data.permissions) - _VALID_PERMISSIONS
    if unknown:
        raise HTTPException(400, f"未知权限点: {sorted(unknown)}")
    role.label = data.label or role.label
    role.permissions = sorted(set(data.permissions))
    await db.commit()
    await load_roles(db)
    from app.core.role_sync import publish_roles_changed

    await publish_roles_changed()
    return {"name": role.name, "label": role.label, "permissions": role.permissions}


@router.delete("/{name}")
async def delete_role(
    name: str,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_admin),
):
    if name in permissions.ROLE_PERMISSIONS:
        raise HTTPException(400, "内置角色不可删除")
    role = (await db.execute(select(Role).where(Role.name == name))).scalar_one_or_none()
    if not role:
        raise HTTPException(404, "角色不存在")
    # 还有用户挂着这个角色时不能删：删完后这些用户的 permissions_for_role
    # 变空，等于被静默锁死（接口全 403，日志里也没有任何痕迹）。
    in_use = (
        await db.execute(
            select(func.count()).select_from(User).where(User.role == name)
        )
    ).scalar() or 0
    if in_use:
        raise HTTPException(
            409, f"还有 {in_use} 个用户属于该角色，请先调整这些用户的角色再删除"
        )
    await db.delete(role)
    await db.commit()
    await load_roles(db)
    from app.core.role_sync import publish_roles_changed

    await publish_roles_changed()
    return {"deleted": name}
