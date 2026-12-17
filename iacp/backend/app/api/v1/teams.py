"""团队（部门）管理接口。

读接口对登录用户开放：知识条目的"共享给团队"弹窗需要列出可选团队。
写接口归 ``user:manage``（admin 与 biz_admin 持有），与用户管理同一管理线。
"""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission, require_user
from app.core.audit import record
from app.schemas.team import TeamCreate
from app.services import team_service

router = APIRouter(prefix="/teams", tags=["teams"])


def _audit_kwargs(user: dict) -> dict:
    return {
        "actor_id": str(user.get("id") or ""),
        "actor_name": str(user.get("username") or ""),
        "actor_role": str(user.get("role") or ""),
    }


@router.get("")
async def list_teams(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """列出全部团队（登录用户可读，用于选择共享目标）。"""
    require_user(request)
    return {"items": await team_service.list_teams(db)}


@router.post("")
async def create_team(
    body: TeamCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("user:manage")),
):
    """新建团队。"""
    team = await team_service.create_team(db, body.name, body.description)
    await record(
        db,
        **_audit_kwargs(user),
        action="POST team",
        target_type="team",
        target_id=team["id"],
        detail={"name": team["name"]},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return team


@router.delete("/{team_id}")
async def delete_team(
    team_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("user:manage")),
):
    """删除团队：成员移出团队，团队可见条目收回私有。"""
    result = await team_service.delete_team(db, team_id)
    await record(
        db,
        **_audit_kwargs(user),
        action="DELETE team",
        target_type="team",
        target_id=team_id,
        detail={
            "members_detached": result["members_detached"],
            "articles_demoted": result["articles_demoted"],
        },
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return result
