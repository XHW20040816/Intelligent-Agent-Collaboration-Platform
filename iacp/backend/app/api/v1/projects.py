import os
import asyncio
import mimetypes
import zipfile
import uuid
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, Body, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.api.deps import get_db, require_user, can_access_owned, owner_query_filter
from app.models.project import Project
from app.schemas.project import ProjectResponse, ProjectRename

PROJECTS_DIR = Path(__file__).resolve().parent.parent.parent.parent / "uploads" / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

router = APIRouter(prefix="/projects", tags=["projects"])

# 上传/解压上限，避免超大文件或 zip bomb 打爆内存与磁盘
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACT_BYTES = 200 * 1024 * 1024
MAX_SINGLE_EXTRACT_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2000
_EXTRACT_CHUNK = 1024 * 1024
# 在线预览的最大文本大小，避免把超大文件读进内存
MAX_TEXT_PREVIEW_BYTES = 1024 * 1024

# 明确按二进制处理的扩展名，避免把图片/jar 等当作文本读取
BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svgz",
    ".pdf", ".zip", ".jar", ".war", ".gz", ".tar", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".pyc",
    ".mp3", ".mp4", ".avi", ".mov", ".wav", ".ogg", ".webm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
}


def _is_binary_path(path: Path) -> bool:
    """按扩展名判断是否二进制文件（无扩展名或未知扩展名按文本尝试）。"""
    return path.suffix.lower() in BINARY_EXTENSIONS


def _extract_zip_to_dir(zip_path: Path, project_dir: Path) -> list[dict]:
    """流式解压 zip（在线程池中执行），按实际写入字节计数防止 zip bomb。

    不信任条目声明的 file_size，逐块读取并累计真实解压大小；任一文件或总量
    超限立即中止，由调用方清理项目目录。
    """
    file_infos: list[dict] = []
    total_written = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise HTTPException(
                status_code=400,
                detail=f"压缩包条目过多（上限 {MAX_ARCHIVE_ENTRIES}）",
            )
        for info in infos:
            member = info.filename
            try:
                extracted_path = _safe_project_path(project_dir, member)
            except HTTPException:
                continue  # 跳过 zip 中的越界条目
            extracted_path.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zf.open(info, "r") as src, open(extracted_path, "wb") as out:
                while True:
                    chunk = src.read(_EXTRACT_CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    total_written += len(chunk)
                    if written > MAX_SINGLE_EXTRACT_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=f"压缩包内单个文件解压后超过 {MAX_SINGLE_EXTRACT_BYTES // (1024 * 1024)}MB",
                        )
                    if total_written > MAX_EXTRACT_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=f"压缩包解压后过大（上限 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB）",
                        )
                    out.write(chunk)
            file_infos.append({"path": member, "size": written})
    return file_infos


def _reject_if_too_large(size: int | None) -> None:
    if size and size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，单次上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
        )


def _safe_project_path(root: Path, rel_path: str) -> Path:
    """安全拼接项目内路径，使用 commonpath 防止同前缀目录绕过。"""
    rel = str(rel_path).replace("\\", "/").lstrip("/")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        common = os.path.commonpath([str(candidate), str(root_resolved)])
    except ValueError:
        common = ""
    if common != str(root_resolved):
        raise HTTPException(status_code=403, detail="路径越界")
    return candidate


def _to_response(p: Project) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "files": p.files or [],
        "file_count": p.file_count or 0,
        "total_size": p.total_size or 0,
        "created_at": p.created_at.isoformat(),
    }


async def _get_owned_project(db: AsyncSession, project_id: str, user: dict) -> Project:
    """按 ID 取项目并校验归属；无权访问统一返回 404，避免泄露资源是否存在。"""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project or not can_access_owned(project.owner_id, user):
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@router.post("/upload", response_model=ProjectResponse, status_code=201)
async def upload_project(
    request: Request,
    file: UploadFile = File(None),
    files: list[UploadFile] = File(None),
    name: str = Form(None),
    description: str = Form(None),
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    project_id = str(uuid.uuid4())
    project_dir = PROJECTS_DIR / project_id
    project_dir.mkdir(parents=True, exist_ok=True)

    file_infos = []

    try:
        if file and file.filename:
            # 单文件上传（支持 zip 或普通文件）
            _reject_if_too_large(getattr(file, "size", None))
            content = await file.read()
            _reject_if_too_large(len(content))
            if file.filename.lower().endswith(".zip"):
                zip_path = _safe_project_path(project_dir, file.filename)
                await asyncio.to_thread(zip_path.write_bytes, content)
                try:
                    file_infos = await asyncio.to_thread(_extract_zip_to_dir, zip_path, project_dir)
                except zipfile.BadZipFile:
                    raise HTTPException(status_code=400, detail="无效的 zip 文件")
                finally:
                    await asyncio.to_thread(lambda: zip_path.unlink(missing_ok=True))
                project_name = name or file.filename[:-4]
            else:
                dest = _safe_project_path(project_dir, file.filename)
                await asyncio.to_thread(dest.write_bytes, content)
                size = (await asyncio.to_thread(dest.stat)).st_size
                file_infos.append({"path": file.filename, "size": size})
                project_name = name or file.filename
        elif files:
            uploaded_total = 0
            for f in files:
                if not f.filename:
                    continue
                _reject_if_too_large(getattr(f, "size", None))
                content = await f.read()
                uploaded_total += len(content)
                _reject_if_too_large(uploaded_total)
                dest = _safe_project_path(project_dir, f.filename)
                await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(dest.write_bytes, content)
                size = (await asyncio.to_thread(dest.stat)).st_size
                file_infos.append({"path": f.filename, "size": size})
            project_name = name or "多文件项目"
        else:
            raise HTTPException(status_code=400, detail="请上传文件（zip 或普通文件）")
    except Exception:
        # 上传/解压失败时清理半成品目录
        await asyncio.to_thread(shutil.rmtree, project_dir, True)
        raise

    total_size = sum(f["size"] for f in file_infos)

    project = Project(
        id=project_id,
        name=project_name,
        description=description,
        owner_id=user["id"],
        files=file_infos,
        file_count=len(file_infos),
        total_size=total_size,
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return _to_response(project)


@router.get("", response_model=list[ProjectResponse])
async def list_projects(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    user = require_user(request)
    offset = (page - 1) * page_size
    stmt = select(Project).order_by(Project.created_at.desc())
    owner_filter = owner_query_filter(Project, user)
    if owner_filter is not None:
        stmt = stmt.where(owner_filter)
    result = await db.execute(stmt.offset(offset).limit(page_size))
    projects = result.scalars().all()
    return [_to_response(p) for p in projects]


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user)
    return _to_response(project)


@router.put("/{project_id}/name", response_model=ProjectResponse)
async def rename_project(
    project_id: str,
    body: ProjectRename,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user)
    project.name = body.name.strip()
    await db.commit()
    await db.refresh(project)
    return _to_response(project)


@router.get("/{project_id}/tree")
async def get_project_tree(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user)
    files = project.files or []
    if not files:
        return {"tree": []}
    paths = sorted(f.get("path", "") for f in files)
    root: dict = {}
    for p in paths:
        parts = p.replace("\\", "/").split("/")
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = None
    def build(node: dict) -> list:
        items = []
        for name, children in sorted(node.items()):
            items.append({"name": name, "type": "file" if children is None else "folder", "children": build(children) if children else None})
        return items
    return {"tree": build(root)}


@router.get("/{project_id}/download/{file_path:path}")
async def download_project_file(
    project_id: str,
    file_path: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """下载项目内文件（二进制文件不经过文本预览接口）。"""
    user = require_user(request)
    await _get_owned_project(db, project_id, user)

    full_path = _safe_project_path(PROJECTS_DIR / project_id, file_path)
    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type = mimetypes.guess_type(full_path.name)[0] or "application/octet-stream"
    return FileResponse(full_path, media_type=media_type, filename=full_path.name)


@router.get("/{project_id}/files/{file_path:path}")
async def read_project_file(
    project_id: str,
    file_path: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    await _get_owned_project(db, project_id, user)

    full_path = _safe_project_path(PROJECTS_DIR / project_id, file_path)

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    size = (await asyncio.to_thread(full_path.stat)).st_size

    def _binary_payload() -> dict:
        return {
            "path": file_path,
            "binary": True,
            "size": size,
            "content_type": mimetypes.guess_type(full_path.name)[0] or "application/octet-stream",
            "download_url": str(
                request.url_for(
                    "download_project_file",
                    project_id=project_id,
                    file_path=file_path,
                )
            ),
        }

    # 扩展名明确为二进制时直接返回元信息，不再读取内容
    if _is_binary_path(full_path):
        return _binary_payload()

    if size > MAX_TEXT_PREVIEW_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，不支持在线预览（上限 {MAX_TEXT_PREVIEW_BYTES // 1024}KB），请下载查看",
        )
    try:
        content = await asyncio.to_thread(full_path.read_text, encoding="utf-8")
    except (UnicodeDecodeError, ValueError):
        # 扩展名未知但内容不是合法 UTF-8 → 按二进制处理
        return _binary_payload()
    return {"path": file_path, "binary": False, "content": content}


class FileWriteBody(BaseModel):
    content: str


@router.put("/{project_id}/files/{file_path:path}")
async def write_project_file(
    project_id: str,
    file_path: str,
    body: FileWriteBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user)

    full_path = _safe_project_path(PROJECTS_DIR / project_id, file_path)

    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_text(body.content, encoding="utf-8")

    new_size = full_path.stat().st_size
    files = list(project.files or [])
    for f in files:
        if f.get("path") == file_path:
            f["size"] = new_size
            break
    else:
        files.append({"path": file_path, "size": new_size})
        project.file_count = len(files)
    project.files = files
    project.total_size = sum(f.get("size", 0) for f in files)
    await db.commit()

    return {"path": file_path, "written": True}


@router.delete("/{project_id}")
async def delete_project(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user)

    project_dir = PROJECTS_DIR / project_id
    if project_dir.exists():
        shutil.rmtree(project_dir)

    await db.delete(project)
    await db.commit()
    return {"deleted": project_id}
