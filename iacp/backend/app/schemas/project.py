from typing import Optional
from pydantic import BaseModel


class FileInfo(BaseModel):
    path: str
    size: int


class ProjectCreate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


class ProjectResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    files: list[FileInfo] = []
    file_count: int
    total_size: int
    created_at: str


class ProjectRename(BaseModel):
    name: str
