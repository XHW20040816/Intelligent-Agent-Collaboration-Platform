from typing import Optional
from pydantic import BaseModel


class OrganizeRequest(BaseModel):
    top_n: Optional[int] = 10


class ConceptCreate(BaseModel):
    name: str
    definition: str = ""
    synonyms: list[str] = []
    domain: str = ""
    parent_id: Optional[str] = None
