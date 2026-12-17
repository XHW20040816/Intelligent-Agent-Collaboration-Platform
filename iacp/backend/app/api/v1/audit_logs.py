from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.core import audit

router = APIRouter(prefix="/audit-logs", tags=["audit"])


@router.get("")
async def list_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    action: str = Query(""),
    target_type: str = Query(""),
    actor_id: str = Query(""),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("audit:read")),
):
    """管理员/运维管理员查看结构化审计日志。"""
    return await audit.list_logs(db, page, page_size, action, target_type, actor_id)


@router.get("/chain/verify")
async def verify_audit_chain(
    limit: int = Query(1000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("audit:read")),
):
    """重放审计日志哈希链，检测历史记录是否被篡改。"""
    from app.services import audit_chain

    return await audit_chain.verify(db, limit)


@router.post("/purge")
async def purge_audit_logs(
    days: int = Query(..., ge=1, le=3650),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_permission("audit:purge")),
):
    """按保留期清理审计日志（仅从链头截断），并刷新校验锚点。

    清空是不可逆操作，不能复用 audit:read：审计员可以看日志，但不应能
    在发现异常后把证据删掉。该权限只授予 admin（或显式授予的自定义角色）。
    """
    from app.core import audit
    from app.services import audit_chain

    result = await audit_chain.purge_old(db, days)
    await audit.record(
        db,
        actor_id=str(user.get("id") or ""),
        actor_name=str(user.get("username") or ""),
        actor_role=str(user.get("role") or ""),
        action="audit purge",
        target_type="audit_logs",
        detail=result,
    )
    return result
