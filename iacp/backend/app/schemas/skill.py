from datetime import datetime
from typing import Optional

from pydantic import BaseModel, field_serializer

from app.core.time_utils import iso_utc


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

    # 库里是 naive UTC，直接序列化会让前端按本地时间解析（差 8 小时）
    @field_serializer("created_at", "updated_at")
    def _serialize_utc(self, value: datetime):
        return iso_utc(value)
