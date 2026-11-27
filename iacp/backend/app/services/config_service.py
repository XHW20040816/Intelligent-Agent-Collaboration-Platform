from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.models.config import SystemConfig

DEFAULT_MODE = "standard"


async def get_mode(db: AsyncSession) -> str:
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.key == "mode")
    )
    row = result.scalar_one_or_none()
    if row is None:
        db.add(SystemConfig(key="mode", value=DEFAULT_MODE))
        try:
            await db.commit()
        except IntegrityError:
            # 并发首次初始化时其它请求已插入，回滚后重新读取
            await db.rollback()
            result = await db.execute(
                select(SystemConfig).where(SystemConfig.key == "mode")
            )
            row = result.scalar_one_or_none()
            return row.value if row else DEFAULT_MODE
        return DEFAULT_MODE
    return row.value


async def set_mode(db: AsyncSession, mode: str) -> str:
    if mode not in ("demo", "standard"):
        raise ValueError("mode must be 'demo' or 'standard'")
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.key == "mode")
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = SystemConfig(key="mode", value=mode)
        db.add(row)
    else:
        row.value = mode
    await db.commit()
    return mode
