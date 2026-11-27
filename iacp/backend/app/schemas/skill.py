from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class SkillConfigBase(BaseModel):
    name: str
    display_name: str
    description: str = ""
    enabled: bool = True
    content: str = ""
    config: dict = {}


class SkillConfigCreate(SkillConfigBase):
    pass


class SkillConfigUpdate(BaseModel):
    display_name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    content: Optional[str] = None
    config: Optional[dict] = None


class SkillConfigResponse(SkillConfigBase):
    id: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
