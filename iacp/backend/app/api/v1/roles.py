from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_admin
from app.core import permissions
from app.models.role import Role

router = APIRouter(prefix="/roles", tags=["roles"])

_VALID_PERMISSIONS = {
    "agent:manage", "config:manage", "user:manage",
    "knowledge:manage", "message:read", "audit:read",
}


class RolePayload(BaseModel):
    name: str = Field(min_length=2, max_length=40, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = ""
    permissions: list[str]


async def load_roles(db: AsyncSession) -> None:
    rows = (await db.execute(select(Role))).scalars().all()
    permissions.apply_custom_roles(
        [{"name": r.name, "label": r.label, "permissions": r.permissions} for r in rows]
    )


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
    await db.delete(role)
    await db.commit()
    await load_roles(db)
    from app.core.role_sync import publish_roles_changed

    await publish_roles_changed()
    return {"deleted": name}
