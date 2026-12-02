from typing import Any, Optional

from pydantic import BaseModel


class FileInfo(BaseModel):
    path: str
    size: int = 0
    # 产物来源与可信度：哪些节点写了这个文件、语法是否通过、是否被多节点争抢
    owners: list[str] = []
    valid: bool = True
    syntax_error: Optional[str] = None
    conflict: bool = False
    # 产出该文件的节点（便于按节点定位"半成品"里的哪一块）
    node: Optional[str] = None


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
    # building / partial / ready / broken
    status: str = "ready"
    status_detail: dict[str, Any] = {}
    verify: dict[str, Any] = {}


class ProjectRename(BaseModel):
    name: str
