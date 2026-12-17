"""组织（多租户）管理面。

权限线跟用户/团队一致：admin 与 biz_admin 可管理组织；ops_admin 不管人。
所有写接口在路由级声明 ``user:manage``，中间件路径规则再兜一层，避免
"新增路由忘了登记，默认登录即可写"。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.schemas.organization import (
    OrganizationCreate,
    OrganizationQuotaUpdate,
    OrganizationUpdate,
)
from app.services import organization_service as orgs

router = APIRouter(
    prefix="/organizations",
    tags=["organizations"],
    dependencies=[Depends(require_permission("user:manage"))],
)


def _translate(exc: Exception) -> HTTPException:
    if isinstance(exc, orgs.OrganizationError):
        return HTTPException(status_code=exc.status_code, detail=str(exc))
    # 非领域异常（数据库断开、代码 bug）不要伪装成 400：交给全局 500
    # 处理并保留堆栈，否则管理面看到的永远是"参数错误"，排查会被误导。
    raise exc


def _user(request: Request) -> dict:
    return getattr(request.state, "user", None) or {}


@router.get("")
async def list_organizations(request: Request, db: AsyncSession = Depends(get_db)):
    """组织列表（含成员数与配额），供管理面总览。"""
    _user(request)
    return {"organizations": await orgs.list_orgs(db)}


@router.post("", status_code=201)
async def create_organization(
    data: OrganizationCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    payload = data.model_dump()
    quota = payload.pop("quota", None)
    payload["owner_id"] = payload.get("owner_id") or _user(request).get("id")
    try:
        return await orgs.create_org(db, **payload, quota=quota)
    except Exception as exc:  # noqa: BLE001 - 统一翻译组织领域异常
        raise _translate(exc) from exc


@router.get("/{org_id}")
async def get_organization(org_id: str, db: AsyncSession = Depends(get_db)):
    try:
        return await orgs.get_org_view(db, org_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.patch("/{org_id}")
async def update_organization(
    org_id: str,
    data: OrganizationUpdate,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await orgs.update_org(db, org_id, data.model_dump(exclude_unset=True))
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.delete("/{org_id}")
async def delete_organization(org_id: str, db: AsyncSession = Depends(get_db)):
    try:
        return await orgs.delete_org(db, org_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.put("/{org_id}/quotas")
async def set_organization_quota(
    org_id: str,
    data: OrganizationQuotaUpdate,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await orgs.set_quota(db, org_id, data.model_dump())
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.get("/{org_id}/members")
async def list_organization_members(org_id: str, db: AsyncSession = Depends(get_db)):
    try:
        return {"members": await orgs.list_members(db, org_id)}
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.put("/{org_id}/members/{user_id}")
async def assign_organization_member(
    org_id: str, user_id: str, db: AsyncSession = Depends(get_db)
):
    """把用户加入组织；用户已有组织时直接迁移（一个用户只属于一个组织）。"""
    try:
        return await orgs.assign_member(db, org_id, user_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.delete("/{org_id}/members/{user_id}")
async def remove_organization_member(
    org_id: str, user_id: str, db: AsyncSession = Depends(get_db)
):
    try:
        return await orgs.remove_member(db, org_id, user_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc


@router.get("/{org_id}/usage")
async def organization_usage(org_id: str, db: AsyncSession = Depends(get_db)):
    """用量汇总：模型费用（当月）、存储、在途任务与配额水位。"""
    try:
        return await orgs.usage(db, org_id)
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc) from exc
