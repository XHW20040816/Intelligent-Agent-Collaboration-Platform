from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.skill import SkillConfig
from app.schemas.skill import SkillConfigCreate, SkillConfigUpdate


async def list_skills(db: AsyncSession) -> list[SkillConfig]:
    result = await db.execute(
        select(SkillConfig).order_by(SkillConfig.name)
    )
    return list(result.scalars().all())


async def get_skill(db: AsyncSession, skill_id: str) -> SkillConfig | None:
    result = await db.execute(
        select(SkillConfig).where(SkillConfig.id == skill_id)
    )
    return result.scalar_one_or_none()


async def create_skill(db: AsyncSession, data: SkillConfigCreate) -> SkillConfig:
    skill = SkillConfig(
        name=data.name,
        display_name=data.display_name,
        description=data.description,
        enabled=data.enabled,
        content=data.content,
        config=data.config,
    )
    db.add(skill)
    await db.commit()
    await db.refresh(skill)
    return skill


async def update_skill(db: AsyncSession, skill_id: str, data: SkillConfigUpdate) -> SkillConfig | None:
    skill = await get_skill(db, skill_id)
    if skill is None:
        return None
    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(skill, key, value)
    await db.commit()
    await db.refresh(skill)
    return skill


async def delete_skill(db: AsyncSession, skill_id: str) -> bool:
    skill = await get_skill(db, skill_id)
    if skill is None:
        return False
    await db.delete(skill)
    await db.commit()
    return True


async def toggle_skill(db: AsyncSession, skill_id: str) -> SkillConfig | None:
    skill = await get_skill(db, skill_id)
    if skill is None:
        return None
    # 原子翻转：多 worker 并发 toggle 时用 SQL 的 NOT 运算，避免读改写丢失翻转
    await db.execute(
        update(SkillConfig)
        .where(SkillConfig.id == skill_id)
        .values(enabled=~SkillConfig.enabled)
    )
    await db.commit()
    await db.refresh(skill)
    return skill
