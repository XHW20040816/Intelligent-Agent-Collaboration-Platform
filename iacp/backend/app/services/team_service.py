"""团队（部门）服务：组织主体的增删查与用户分队。

团队是知识条目 ``visibility=team`` 的判定主体。它与权限角色解耦：
角色决定"能做什么"（能不能改 Agent、能不能管用户），团队决定"能看到
谁的知识"。这样调整某人的角色不会连带改变历史条目的共享范围。
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import iso_utc
from app.models.knowledge import KnowledgeArticle
from app.models.team import Team
from app.models.user import User


async def list_teams(db: AsyncSession) -> list[dict]:
    """全部团队及成员数。团队名不是敏感信息，登录用户可读（共享弹窗要选团队）。"""
    rows = (
        await db.execute(
            select(Team, func.count(User.id))
            .outerjoin(User, User.team_id == Team.id)
            .group_by(Team.id)
            .order_by(Team.name)
        )
    ).all()
    return [
        {
            "id": team.id,
            "name": team.name,
            "description": team.description or "",
            "member_count": count,
            "created_at": iso_utc(team.created_at),
        }
        for team, count in rows
    ]


async def create_team(db: AsyncSession, name: str, description: str = "") -> dict:
    """新建团队；同名直接 409，避免两个"研发部"给出不同可见范围。

    先查后插存在竞态：两个并发请求都能通过 exists 检查，随后插入撞唯一约束。
    那种情况下裸 IntegrityError 会变成 500，而实际语义就是"重名"，所以
    捕获后回滚并按 409 返回，和串行请求的表现一致。
    """
    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="团队名称不能为空")
    exists = (
        await db.execute(select(Team.id).where(Team.name == name))
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(status_code=409, detail="团队名称已存在")
    team = Team(name=name, description=(description or "").strip())
    db.add(team)
    try:
        await db.commit()
    except IntegrityError as _exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="团队名称已存在") from _exc
    await db.refresh(team)
    return {
        "id": team.id,
        "name": team.name,
        "description": team.description or "",
        "member_count": 0,
        "created_at": iso_utc(team.created_at),
    }


async def delete_team(db: AsyncSession, team_id: str) -> dict:
    """删除团队：先把成员移出、团队可见条目收回私有，再删。

    直接删表会让 users.team_id / knowledge_articles.team_id 指向不存在的团队，
    表现为"设过团队可见的条目突然谁都不看不到"，且无法回滚判断原本属于谁。
    这里显式收敛：条目降级为 private（所有者重新共享），成员的 team_id 清空。
    """
    team = await db.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="团队不存在")
    members = (
        await db.execute(update(User).where(User.team_id == team_id).values(team_id=None))
    ).rowcount or 0
    demoted = (
        await db.execute(
            update(KnowledgeArticle)
            .where(
                KnowledgeArticle.team_id == team_id,
                KnowledgeArticle.visibility == "team",
            )
            .values(visibility="private", team_id=None)
        )
    ).rowcount or 0
    await db.delete(team)
    await db.commit()
    return {"deleted": team_id, "members_detached": members, "articles_demoted": demoted}


async def assign_user_team(
    db: AsyncSession, user_id: str, team_id: str | None
) -> dict:
    """把用户加入/移出团队（team_id 为空表示移出）。"""
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    target = (team_id or "").strip()
    if target:
        team = await db.get(Team, target)
        if team is None:
            raise HTTPException(status_code=404, detail="团队不存在")
    user.team_id = target or None
    await db.commit()
    await db.refresh(user)
    return {"id": user.id, "team_id": user.team_id}
