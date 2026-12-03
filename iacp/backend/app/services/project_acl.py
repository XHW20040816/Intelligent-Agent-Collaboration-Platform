"""项目资源级 ACL：单项目授权给指定用户/角色，支持临时授权与项目转交。

权限层级 read < write < manage：
- read  ：查看项目、文件树、下载；
- write ：更新文件、触发验证；
- manage：删除项目、修改 ACL、转交所有权。
owner 与 admin 始终拥有全部权限；授权带 expires_at 时过期自动失效。
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.permission import ProjectAcl
from app.models.project import Project

PERM_LEVELS = {"read": 0, "write": 1, "manage": 2}


def _has_level(granted: str, needed: str) -> bool:
    return PERM_LEVELS.get(granted, -1) >= PERM_LEVELS.get(needed, 99)


def _not_expired(row: ProjectAcl) -> bool:
    if row.expires_at is None:
        return True
    expires = row.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires > datetime.now(timezone.utc)


async def list_acls(db: AsyncSession, project_id: str) -> list[dict]:
    rows = (
        await db.execute(
            select(ProjectAcl)
            .where(ProjectAcl.project_id == project_id)
            .order_by(ProjectAcl.created_at.asc())
        )
    ).scalars().all()
    return [
        {
            "id": r.id,
            "grantee_type": r.grantee_type,
            "grantee_id": r.grantee_id,
            "perm": r.perm,
            "expires_at": r.expires_at.isoformat() if r.expires_at else "",
        }
        for r in rows
    ]


async def grant(
    db: AsyncSession,
    project_id: str,
    grantee_type: str,
    grantee_id: str,
    perm: str,
    expires_at: datetime | None = None,
) -> dict:
    if grantee_type not in ("user", "role"):
        raise ValueError("grantee_type 必须是 user/role")
    if perm not in PERM_LEVELS:
        raise ValueError("perm 必须是 read/write/manage")
    row = ProjectAcl(
        project_id=project_id,
        grantee_type=grantee_type,
        grantee_id=grantee_id,
        perm=perm,
        expires_at=expires_at,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return {
        "id": row.id,
        "grantee_type": row.grantee_type,
        "grantee_id": row.grantee_id,
        "perm": row.perm,
        "expires_at": row.expires_at.isoformat() if row.expires_at else "",
    }


async def revoke(db: AsyncSession, project_id: str, acl_id: str) -> bool:
    result = await db.execute(
        delete(ProjectAcl).where(
            ProjectAcl.project_id == project_id, ProjectAcl.id == acl_id
        )
    )
    await db.commit()
    return result.rowcount > 0


async def has_access(
    db: AsyncSession,
    project: Project,
    user: dict,
    perm: str = "read",
) -> bool:
    """owner/管理员直接放行；否则查 ACL（含角色授权与过期判断）。"""
    if user.get("role") == "admin":
        return True
    if project.owner_id and project.owner_id == user.get("id"):
        return True
    uid = str(user.get("id") or "")
    role = str(user.get("role") or "")
    rows = (
        await db.execute(
            select(ProjectAcl).where(
                ProjectAcl.project_id == project.id,
                ProjectAcl.grantee_id.in_([g for g in (uid, role) if g]),
            )
        )
    ).scalars().all()
    for row in rows:
        if not _not_expired(row):
            continue
        if _has_level(row.perm, perm):
            return True
    return False


async def require_access(
    db: AsyncSession,
    project: Project,
    user: dict,
    perm: str = "read",
) -> None:
    if not await has_access(db, project, user, perm):
        # 统一 404，避免泄露资源存在性
        raise HTTPException(status_code=404, detail="项目不存在")


async def granted_project_ids(db: AsyncSession, user: dict) -> list[str]:
    """当前用户经 ACL 获得的项目 ID（含过期过滤），供列表查询合并。"""
    uid = str(user.get("id") or "")
    role = str(user.get("role") or "")
    if not uid and not role:
        return []
    rows = (
        await db.execute(
            select(ProjectAcl).where(
                ProjectAcl.grantee_id.in_([g for g in (uid, role) if g])
            )
        )
    ).scalars().all()
    return sorted({r.project_id for r in rows if _not_expired(r)})


async def transfer_owner(
    db: AsyncSession,
    project: Project,
    new_owner_id: str,
) -> Project:
    """转交所有权；原所有者可选择性降级为 manage 授权（由调用方决定）。"""
    project.owner_id = new_owner_id
    await db.commit()
    await db.refresh(project)
    return project
