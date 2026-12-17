"""组织管理面的请求模型。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class OrganizationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=100)
    slug: str | None = Field(default=None, max_length=64)
    owner_id: str | None = Field(default=None, max_length=64)
    note: str = Field(default="", max_length=500)
    quota: "OrganizationQuotaUpdate | None" = None

    @field_validator("slug")
    @classmethod
    def _slug_chars(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if cleaned and not all(c.isalnum() or c in "-_" for c in cleaned):
            raise ValueError("slug 只能包含字母、数字、- 和 _")
        return cleaned or None


class OrganizationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    status: str | None = Field(default=None, pattern="^(active|suspended)$")
    note: str | None = Field(default=None, max_length=500)


class OrganizationQuotaUpdate(BaseModel):
    """配额字段；``None``/``0`` 都表示不限，而不是"锁死"。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    monthly_llm_limit: float | None = Field(default=None, ge=0)
    storage_bytes: int | None = Field(default=None, ge=0)
    max_members: int | None = Field(default=None, ge=0)
    max_inflight_tasks: int | None = Field(default=None, ge=0)
    note: str = Field(default="", max_length=500)


OrganizationCreate.model_rebuild()
