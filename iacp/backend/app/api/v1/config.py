from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.services.agent_service import activate_all_agents

router = APIRouter(prefix="/config", tags=["config"])


@router.post("/activate-all")
async def batch_activate(db: AsyncSession = Depends(get_db)):
    count = await activate_all_agents(db)
    return {"activated": count}
