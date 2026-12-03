from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.services.agent_service import activate_all_agents
from app.services.config_service import get_mode, set_mode

router = APIRouter(prefix="/config", tags=["config"])


@router.get("")
async def get_config(db: AsyncSession = Depends(get_db)):
    mode = await get_mode(db)
    return {"mode": mode}


@router.put("")
async def update_config(data: dict, request: Request, db: AsyncSession = Depends(get_db)):
    from app.core.audit import record_change

    mode = data.get("mode")
    if not isinstance(mode, str) or not mode.strip():
        raise HTTPException(status_code=400, detail="缺少合法的 mode 字段")
    before = {"mode": await get_mode(db)}
    try:
        mode = await set_mode(db, mode.strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_change(
        db,
        actor=getattr(request.state, "user", {}) or {},
        action="PUT config.mode",
        target_type="config",
        target_id="system",
        before=before,
        after={"mode": mode},
        fields=["mode"],
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {"mode": mode}


@router.post("/activate-all")
async def batch_activate(db: AsyncSession = Depends(get_db)):
    count = await activate_all_agents(db)
    return {"activated": count}
