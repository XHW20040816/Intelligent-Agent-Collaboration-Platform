"""知识条目的可见性 ACL：在"按用户归属隔离"之上增加项目级 / 团队级共享。

四级可见性：

- ``private``：仅 owner（归属为 NULL 的全局条目仅管理员可见，与改造前一致）；
- ``project``：条目所在项目的成员可见——项目所有者 + ``project_acls`` 授权用户/角色；
- ``team``：与条目同属一个团队的用户可见（``users.team_id``）；团队是独立的
  组织主体（``teams`` 表），不再借用权限角色——角色只管"能做什么"，
  团队管"能看到谁的知识"，两者解耦后调角色不会改变历史条目的共享范围；
- ``public``：所有登录用户可见。

证据层（Chroma 里的原始任务产物）**不参与**共享：那里存的是生成代码与配置，
归属隔离更严格才是对的；本模块只作用于 LLMWiki 整理后的知识条目。
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KnowledgeArticle
from app.models.project import Project

VISIBILITIES = ("private", "project", "team", "public")
DEFAULT_VISIBILITY = "private"


def normalize_visibility(value: str | None) -> str:
    """把外部传入的可见性收敛到合法值；非法值直接报错，不静默降级。"""
    visibility = (value or "").strip().lower() or DEFAULT_VISIBILITY
    if visibility not in VISIBILITIES:
        raise ValueError(f"visibility 必须是 {'/'.join(VISIBILITIES)} 之一")
    return visibility


@dataclass(frozen=True)
class KnowledgeScope:
    """一次请求的知识可见范围（管理员场景 is_admin=True 表示全量）。"""

    uid: str = ""
    team_id: str = ""
    project_ids: frozenset[str] = frozenset()
    is_admin: bool = False

    def allows(self, article) -> bool:
        """单条判定：与 :meth:`clause` 的 SQL 条件保持同一口径。"""
        if self.is_admin:
            return True
        if self.uid and article.owner_id and article.owner_id == self.uid:
            return True
        visibility = getattr(article, "visibility", DEFAULT_VISIBILITY) or DEFAULT_VISIBILITY
        if visibility == "public":
            return True
        if visibility == "team":
            team_id = getattr(article, "team_id", "") or ""
            return bool(self.team_id) and team_id == self.team_id
        if visibility == "project":
            project_id = getattr(article, "project_id", "") or ""
            return bool(project_id) and project_id in self.project_ids
        return False

    def clause(self):
        """列表/检索用的 SQL 过滤条件；管理员返回 None 表示不过滤。"""
        if self.is_admin:
            return None
        clauses = [KnowledgeArticle.visibility == "public"]
        if self.uid:
            clauses.append(KnowledgeArticle.owner_id == self.uid)
        if self.team_id:
            clauses.append(
                and_(
                    KnowledgeArticle.visibility == "team",
                    KnowledgeArticle.team_id == self.team_id,
                )
            )
        if self.project_ids:
            clauses.append(
                and_(
                    KnowledgeArticle.visibility == "project",
                    KnowledgeArticle.project_id.in_(sorted(self.project_ids)),
                )
            )
        return or_(*clauses)


async def _team_id_of(db: AsyncSession, uid: str) -> str:
    """当前用户所属团队；查不到（内部调用 / 用户已删）返回空串。"""
    if not uid:
        return ""
    from app.models.user import User

    user = await db.get(User, uid)
    if user is None:
        return ""
    return str(getattr(user, "team_id", "") or "")


async def build_scope(db: AsyncSession, user: dict) -> KnowledgeScope:
    """按当前用户构造可见范围；非管理员额外查询其团队与可见项目集合。"""
    if user.get("role") == "admin":
        return KnowledgeScope(is_admin=True)
    uid = str(user.get("id") or "")
    project_ids: set[str] = set()
    if not uid:
        return KnowledgeScope()
    team_id = await _team_id_of(db, uid)
    owned = (
        await db.execute(select(Project.id).where(Project.owner_id == uid))
    ).scalars().all()
    project_ids.update(str(pid) for pid in owned)
    from app.services import project_acl

    project_ids.update(await project_acl.granted_project_ids(db, user))
    return KnowledgeScope(
        uid=uid, team_id=team_id, project_ids=frozenset(project_ids)
    )


async def can_manage(db: AsyncSession, article, user: dict) -> bool:
    """改可见性/删除：owner 或管理员；其它人只能读（或根本看不到）。"""
    if user.get("role") == "admin":
        return True
    return bool(article.owner_id) and article.owner_id == str(user.get("id") or "")


async def set_visibility(
    db: AsyncSession,
    article,
    user: dict,
    visibility: str,
    project_id: str | None = None,
    team_id: str | None = None,
) -> object:
    """修改条目可见性。

    - project：必须给 project_id，且当前用户对该项目有读权限（管理员不限）；
    - team：取显式传入的 team_id，缺省用调用者自己的团队；两者都没有时报错，
      不静默降级成 private（否则调用方以为共享成功，实际没人能看到）。
    """
    visibility = normalize_visibility(visibility)
    if visibility == "project":
        if not project_id:
            raise ValueError("visibility=project 时必须提供 project_id")
        project = await db.get(Project, str(project_id))
        if project is None:
            raise LookupError("项目不存在")
        if user.get("role") != "admin":
            from app.services import project_acl

            if not await project_acl.has_access(db, project, user, "read"):
                raise PermissionError("无权访问该项目")
        article.project_id = str(project_id)
        article.team_id = None
    elif visibility == "team":
        from app.models.team import Team

        target = str(team_id or "").strip() or await _team_id_of(
            db, str(user.get("id") or "")
        )
        if not target:
            raise ValueError(
                "visibility=team 时必须提供 team_id（当前用户未加入任何团队）"
            )
        team = await db.get(Team, target)
        if team is None:
            raise LookupError("团队不存在")
        if user.get("role") != "admin":
            own_team = await _team_id_of(db, str(user.get("id") or ""))
            # 只允许共享给自己所在的团队：否则等于把知识投递给不相干部门
            if own_team != team.id:
                raise PermissionError("只能共享给本人所属的团队")
        article.team_id = team.id
        article.project_id = None
    elif visibility == "public":
        article.project_id = None
        article.team_id = None
    else:
        article.project_id = None
        article.team_id = None
    article.visibility = visibility
    await db.commit()
    await db.refresh(article)
    return article
