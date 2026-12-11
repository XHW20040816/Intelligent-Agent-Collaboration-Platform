from typing import Optional

from pydantic import BaseModel, Field


class OrganizeRequest(BaseModel):
    # 限制整理证据条数：负数会让切片取空，超大值会放大 LLM 调用成本
    top_n: Optional[int] = Field(default=10, ge=1, le=200)


class ConceptCreate(BaseModel):
    name: str
    definition: str = ""
    synonyms: list[str] = []
    domain: str = ""
    parent_id: Optional[str] = None


class ArticleVisibilityUpdate(BaseModel):
    """知识条目可见性调整：project 需 project_id，team 可指定 team_id。

    team_id 缺省时取调用者自己所属团队；显式传入只允许本人团队（管理员不限）。
    """

    visibility: str = Field(..., description="private / project / team / public")
    project_id: Optional[str] = Field(
        default=None, description="visibility=project 时的归属项目"
    )
    team_id: Optional[str] = Field(
        default=None, description="visibility=team 时的目标团队，缺省为本人团队"
    )
