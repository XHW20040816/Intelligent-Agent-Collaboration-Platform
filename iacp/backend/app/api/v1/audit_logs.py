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
