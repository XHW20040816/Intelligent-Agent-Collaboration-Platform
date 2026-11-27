from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db
from app.services.config_service import get_mode, set_mode
from app.services.agent_service import activate_all_agents

router = APIRouter(prefix="/config", tags=["config"])


@router.get("")
async def get_config(db: AsyncSession = Depends(get_db)):
    mode = await get_mode(db)
    return {"mode": mode}


@router.put("")
async def update_config(data: dict, db: AsyncSession = Depends(get_db)):
    mode = data.get("mode")
    if not isinstance(mode, str) or not mode.strip():
        raise HTTPException(status_code=400, detail="缺少合法的 mode 字段")
    try:
        mode = await set_mode(db, mode.strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"mode": mode}


@router.post("/activate-all")
async def batch_activate(db: AsyncSession = Depends(get_db)):
    count = await activate_all_agents(db)
    return {"activated": count}
