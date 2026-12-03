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
