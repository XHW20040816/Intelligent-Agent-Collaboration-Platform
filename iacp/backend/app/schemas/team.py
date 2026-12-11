from pydantic import BaseModel, Field


class TeamCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="团队名称（唯一）")
    description: str = Field(default="", max_length=500)


class UserTeamUpdate(BaseModel):
    """用户分队：team_id 为空表示移出团队。"""

    team_id: str | None = Field(default=None, description="目标团队 id，null 表示移出")
