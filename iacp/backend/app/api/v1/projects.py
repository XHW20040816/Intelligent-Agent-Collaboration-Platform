import asyncio
import mimetypes
import os
import re
import shutil
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import can_access_owned, get_db, owner_query_filter, require_user
from app.core.audit import record, record_change
from app.core.paths import projects_root
from app.core.redis_client import acquire_lock, release_lock
from app.core.submit_limits import check_submit_quota
from app.core.time_utils import iso_utc
from app.core.virus_scan import ScannerUnavailable, VirusFound, scan_bytes
from app.models.intent import Intent
from app.models.project import Project
from app.schemas.project import ProjectRename, ProjectResponse

# 产物目录可被 PROJECTS_ROOT 覆盖（云上指向 NAS 挂载点）
PROJECTS_DIR = projects_root()

# Windows 盘符绝对路径（C:/x），用于跨平台拒绝非相对路径
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:/")

router = APIRouter(prefix="/projects", tags=["projects"])

# 上传/解压上限，避免超大文件或 zip bomb 打爆内存与磁盘
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACT_BYTES = 200 * 1024 * 1024
MAX_SINGLE_EXTRACT_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2000
_EXTRACT_CHUNK = 1024 * 1024
# 在线预览的最大文本大小，避免把超大文件读进内存
MAX_TEXT_PREVIEW_BYTES = 1024 * 1024

# 压缩包内允许的扩展名（白名单）；可执行文件、脚本宿主与未知二进制一律拒绝。
# 刻意不含 .sh/.ps1/.bat：写入侧（文件树编辑、上传、zip 解压）是同一个白名单，
# 放进来等于允许落一个"双击就能运行"的宿主脚本；当前执行开关全关，但一旦有人
# 打开自动执行或接入 CI，这就是现成的代码执行链。
ALLOWED_EXTENSIONS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".vue", ".java", ".kt", ".go", ".rs",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".rb", ".swift", ".scala",
    ".html", ".htm", ".css", ".scss", ".less", ".xml", ".json", ".json5", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".properties", ".md", ".rst", ".txt", ".csv", ".sql",
    ".gradle", ".pom", ".lock", ".env", ".gitignore", ".dockerignore", ".editorconfig",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".pdf",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
}

# 禁止写入的项目内目录：这些目录会被验证/构建流程当作"可信工具路径"执行
# （典型是 node_modules/typescript/bin/tsc）。允许用户写进去等于把一次点击
# "重新验证"变成主机任意代码执行，必须在写入侧堵死。
PROTECTED_PROJECT_DIRS = {
    "node_modules", "venv", ".venv", "env", "__pycache__", ".git",
    ".sandbox", ".iacp", ".pytest_cache", ".mypy_cache",
}

# 明确按二进制处理的扩展名，避免把图片/jar 等当作文本读取
BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svgz",
    ".pdf", ".zip", ".jar", ".war", ".gz", ".tar", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".pyc",
    ".mp3", ".mp4", ".avi", ".mov", ".wav", ".ogg", ".webm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
}


def _check_archive_member(member: str) -> None:
    """压缩包条目白名单校验；目录条目与无扩展名的点文件放行。"""
    parts = [p for p in member.replace("\\", "/").split("/") if p]
    # 保留目录整段禁止：tsc 木马就藏在 node_modules/typescript/bin/tsc
    for part in parts:
        if part.lower() in PROTECTED_PROJECT_DIRS:
            raise HTTPException(status_code=400, detail=f"压缩包包含保留目录: {member}")
    name = parts[-1] if parts else ""
    if not name:
        return
    suffix = Path(name).suffix.lower()
    if not suffix and name.startswith("."):
        return
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"压缩包包含不允许的文件类型: {member}")


def _check_writable_path(rel_path: str) -> None:
    """在线写入路径校验：保留目录整段禁止，扩展名必须在白名单内。"""
    parts = [p for p in str(rel_path).replace("\\", "/").split("/") if p and p != "."]
    for part in parts:
        if part.lower() in PROTECTED_PROJECT_DIRS:
            raise HTTPException(status_code=403, detail=f"禁止写入保留目录: {part}")
    name = parts[-1] if parts else ""
    suffix = Path(name).suffix.lower() if name else ""
    if suffix and suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不允许写入的文件类型: {suffix}")


def _is_binary_path(path: Path) -> bool:
    """按扩展名判断是否二进制文件（无扩展名或未知扩展名按文本尝试）。"""
    return path.suffix.lower() in BINARY_EXTENSIONS


def _extract_zip_to_dir(zip_path: Path, project_dir: Path) -> list[dict]:
    """流式解压 zip（在线程池中执行），按实际写入字节计数防止 zip bomb。

    不信任条目声明的 file_size，逐块读取并累计真实解压大小；任一文件或总量
    超限立即中止，由调用方清理项目目录。解压前先做内容级检测：嵌套归档
    递归深度与可执行魔数（见 zip_inspect）。
    """
    from app.config import settings as _settings
    from app.services.zip_inspect import inspect_zip_safety

    inspect_zip_safety(
        zip_path,
        max_depth=_settings.zip_max_nested_depth,
        reject_executables=_settings.zip_reject_executables,
    )
    file_infos: list[dict] = []
    total_written = 0
    # 重名条目会被后者静默覆盖：攻击者可以先放一份合规文件通过检查，再用同名
    # 条目覆盖成另一份内容。直接拒绝重复条目，避免"检查的和落盘的不是同一个"。
    seen_members: set[str] = set()
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise HTTPException(
                status_code=400,
                detail=f"压缩包条目过多（上限 {MAX_ARCHIVE_ENTRIES}）",
            )
        for info in infos:
            member = info.filename
            normalized = member.replace("\\", "/")
            if normalized in seen_members:
                raise HTTPException(
                    status_code=400, detail=f"压缩包包含重复条目: {member}"
                )
            seen_members.add(normalized)
            _check_archive_member(member)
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
            # 落库路径统一用 /：Windows 上 zip 条目可能带 \，与磁盘/前端不一致
            file_infos.append({"path": normalized, "size": written})
    return file_infos


def _reject_if_too_large(size: int | None) -> None:
    if size and size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，单次上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
        )


async def _read_upload_capped(file: UploadFile, budget: int) -> bytes:
    """分块读取上传内容，累计超过 budget 立即中止。

    不能直接 `await file.read()`：部分客户端不提供 Content-Length（UploadFile.size
    为 None），一次性读入会把任意大的请求体全部装进内存，几个并发上传就能打爆
    worker。这里按 1MB 分块累计，超限立刻 413。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_EXTRACT_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > budget:
            raise HTTPException(
                status_code=413,
                detail=f"文件过大，单次上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
            )
        chunks.append(chunk)
    # 注意：最终 join 会让整文件同时驻留内存，50MB × 并发上传数即峰值。
    # 上线时 WEB_CONCURRENCY 与 nginx client_max_body_size 需按此容量规划；
    # 超过 50MB 的弱网场景应走 /uploads 分片通道（单片落盘，不驻留整文件）。
    return b"".join(chunks)


def _safe_project_path(root: Path, rel_path: str) -> Path:
    """安全拼接项目内路径，使用 commonpath 防止同前缀目录绕过。"""
    raw = str(rel_path).replace("\\", "/")
    # 项目内路径一律是相对路径。Windows 盘符路径（Z:/x）与 UNC 路径
    # （//host/share）在 POSIX 上不是绝对路径，会被当成普通相对路径拼进项目
    # 目录，跨平台的"越界"判定因此不一致；这里统一拒绝。
    if _DRIVE_PATH_RE.match(raw) or raw.startswith("//"):
        raise HTTPException(status_code=403, detail="路径越界")
    rel = raw.lstrip("/")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        common = os.path.commonpath([str(candidate), str(root_resolved)])
    except ValueError:
        common = ""
    if common != str(root_resolved):
        raise HTTPException(status_code=403, detail="路径越界")
    return candidate


def _dict_field(value, key: str = "message") -> dict:
    """把 JSON 列里的历史遗留值统一成 dict。

    早期版本往 status_detail / verify 里写过纯字符串（如"沙箱不可用，未执行
    启动验证"），而响应模型要求 dict；只要列表里混进一条这样的旧数据，
    整个 /projects 就会 500（表现为前端"加载项目列表失败"）。
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        return {key: value}
    return {}


def _to_response(p: Project) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "files": p.files or [],
        "file_count": p.file_count or 0,
        "total_size": p.total_size or 0,
        "created_at": iso_utc(p.created_at),
        # status 为 NULL 的旧记录产生于"整任务成功才提交"，等价于 ready
        "status": getattr(p, "status", None) or "ready",
        "status_detail": _dict_field(getattr(p, "status_detail", None)),
        "verify": _dict_field(getattr(p, "verify", None), key="detail"),
    }


async def _get_owned_project(
    db: AsyncSession, project_id: str, user: dict, perm: str = "read", action: str = ""
) -> Project:
    """按 ID 取项目并校验归属/ACL；无权访问统一返回 404，避免泄露资源存在性。

    权限层级：owner/admin 全量；其他用户按 project_acls 授权判定
    （read < write < manage，支持生效窗口与操作白名单的细粒度授权）。
    action 传入具体操作名（如 file:write）时，带白名单的授权才生效。
    """
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if not can_access_owned(project.owner_id, user):
        from app.services import project_acl

        await project_acl.require_access(db, project, user, perm, action)
    return project


async def _scan_or_reject(filename: str, content: bytes) -> None:
    try:
        await scan_bytes(filename, content)
    except VirusFound as _exc:
        raise HTTPException(status_code=400, detail=f"文件 {filename} 检出恶意内容，已拒绝上传") from _exc
    except ScannerUnavailable as exc:
        # 配置了扫描器却不可用：拒绝上传，避免带毒文件静默落盘
        raise HTTPException(status_code=503, detail=str(exc)) from exc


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
    # 单次上传即建项目目录，无配额时一个账号可循环打满磁盘。
    await check_submit_quota(user["id"], "upload")
    project_id = str(uuid.uuid4())
    project_dir = PROJECTS_DIR / project_id
    project_dir.mkdir(parents=True, exist_ok=True)
    # _safe_project_path 返回的是 resolve 过的绝对路径，而 PROJECTS_DIR 在
    # 配置成相对路径（如 PROJECTS_ROOT=uploads/projects）时不是绝对路径，
    # 直接 relative_to 会抛 ValueError。统一用 resolve 后的根算相对路径。
    project_root_resolved = project_dir.resolve()

    file_infos = []
    total_size = 0

    try:
        if file and file.filename:
            # 单文件上传（支持 zip 或普通文件）
            _reject_if_too_large(getattr(file, "size", None))
            content = await _read_upload_capped(file, MAX_UPLOAD_BYTES)
            await _scan_or_reject(file.filename, content)
            if file.filename.lower().endswith(".zip"):
                zip_path = _safe_project_path(project_dir, file.filename)
                # multipart 的 filename 可以由脚本带目录（filename=src/a.zip）。
                # 不建父目录会直接 FileNotFoundError → 500，而多文件分支已处理。
                await asyncio.to_thread(zip_path.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(zip_path.write_bytes, content)
                try:
                    file_infos = await asyncio.to_thread(_extract_zip_to_dir, zip_path, project_dir)
                except zipfile.BadZipFile as _exc:
                    raise HTTPException(status_code=400, detail="无效的 zip 文件") from _exc
                finally:
                    await asyncio.to_thread(lambda: zip_path.unlink(missing_ok=True))
                project_name = name or file.filename[:-4]
            else:
                _check_archive_member(file.filename)
                dest = _safe_project_path(project_dir, file.filename)
                await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(dest.write_bytes, content)
                size = (await asyncio.to_thread(dest.stat)).st_size
                # 记录的是规范化后的相对路径（与磁盘一致）。直接存 file.filename
                # 会在 ./a.py、a//b.py、Windows 客户端传来的 dir\a.py 上产生
                # "库里有、盘上没有"的条目，文件树与下载随即 404。
                file_infos.append(
                    {"path": dest.relative_to(project_root_resolved).as_posix(), "size": size}
                )
                project_name = name or file.filename
        elif files:
            uploaded_total = 0
            for f in files:
                if not f.filename:  # pragma: no cover - 浏览器不会提交空文件字段
                    continue
                _reject_if_too_large(getattr(f, "size", None))
                # 剩余预算按已上传量扣减，保证总量不超过 MAX_UPLOAD_BYTES
                content = await _read_upload_capped(f, MAX_UPLOAD_BYTES - uploaded_total)
                await _scan_or_reject(f.filename, content)
                uploaded_total += len(content)
                # 多文件分支必须和单文件/zip 分支走同一套保留目录与扩展名校验；
                # 只做 _safe_project_path 会让 node_modules/typescript/bin/tsc
                # 这类可执行脚本落盘，后续 tsc 验证会把它当代码执行。
                _check_archive_member(f.filename)
                dest = _safe_project_path(project_dir, f.filename)
                await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(dest.write_bytes, content)
                size = (await asyncio.to_thread(dest.stat)).st_size
                # 与单文件分支一致：存规范化后的相对路径，避免库内路径与磁盘
                # 不一致（Windows 的反斜杠、./ 前缀、重复斜杠）。
                file_infos.append(
                    {"path": dest.relative_to(project_root_resolved).as_posix(), "size": size}
                )
            project_name = name or "多文件项目"
        else:
            raise HTTPException(status_code=400, detail="请上传文件（zip 或普通文件）")

        total_size = sum(f["size"] for f in file_infos)
        # 共享卷配额：按项目 owner 累计（含进行中分片会话）。超限时在这里
        # 拒绝，由下面的 except 清理刚写出的半成品目录。
        from app.services import storage_quota

        try:
            await storage_quota.assert_within_quota(db, user["id"], total_size)
        except storage_quota.StorageQuotaExceeded as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception:
        # 上传/解压失败时清理半成品目录
        await asyncio.to_thread(shutil.rmtree, project_dir, True)
        raise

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
    stmt = select(Project).order_by(Project.created_at.desc())
    owner_filter = owner_query_filter(Project, user)
    if owner_filter is not None:
        # 非管理员：本人项目 + ACL 授权项目
        from app.services import project_acl as acl_service

        granted = await acl_service.granted_project_ids(db, user)
        stmt = stmt.where(owner_filter | Project.id.in_(granted) if granted else owner_filter)
    offset = (page - 1) * page_size
    result = await db.execute(stmt.offset(offset).limit(page_size))
    projects = result.scalars().all()
    return [_to_response(p) for p in projects]


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, action="project:read")
    return _to_response(project)


@router.put("/{project_id}/name", response_model=ProjectResponse)
async def rename_project(
    project_id: str,
    body: ProjectRename,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="write", action="project:update")
    old_name = project.name
    project.name = body.name.strip()
    await db.commit()
    await db.refresh(project)
    await record_change(
        db,
        actor=user,
        action="PUT project.name",
        target_type="project",
        target_id=project.id,
        before={"name": old_name},
        after={"name": project.name},
        fields=["name"],
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return _to_response(project)


@router.get("/{project_id}/tree")
async def get_project_tree(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, action="file:read")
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


@router.post("/{project_id}/verify", response_model=ProjectResponse)
async def verify_project_endpoint(
    project_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """手动重新跑一次编译验证。

    为什么需要这个入口：项目状态里的 verify 是"任务结束那一刻"的结论。用户在
    编辑器里把编译错误改好之后，状态还停在 broken、错误还是旧的，唯一的刷新
    办法是重跑整个任务——那等于让用户为一次手改付一次全量生成的钱。
    """
    from app.core.sandbox import verify_project
    from app.models.task import Task

    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="write", action="verify:run")

    # 手动验证会跑 compileall / tsc，开启启动验证后还会执行项目代码。
    # 同一项目被反复点（或多个 worker 同时点）时，两次验证会交错写同一个
    # status/verify，后写的结论可能对应先前的代码。先按用户限流，再按项目串行。
    await check_submit_quota(user["id"], "verify")
    lock_key = f"project:verify:{project.id}"
    lock_token = await acquire_lock(lock_key, ttl_seconds=180, retry_times=0)
    if lock_token is None:
        raise HTTPException(status_code=409, detail="该项目正在验证中，请稍后再试")

    try:
        project_dir = PROJECTS_DIR / project.id
        if not project_dir.is_dir():
            raise HTTPException(status_code=404, detail="项目目录不存在，无法验证")

        # 语言与入口取该项目最近一次任务的规划结果：只有规划知道"入口是 app/main.py"
        spec: dict = {}
        row = (
            await db.execute(
                select(Task.dag_definition)
                .join(Intent, Intent.id == Task.intent_id)
                .where(Intent.project_id == project.id)
                .order_by(Task.created_at.desc())
                .limit(1)
            )
        ).first()
        if row and isinstance(row[0], dict):
            spec = row[0].get("project") or {}

        result = await verify_project(
            project_dir,
            language=spec.get("language") or "",
            entry_points=spec.get("entry_points") or [],
        )

        detail = dict(project.status_detail or {})
        completed = int(detail.get("completed_nodes") or 0)
        total = int(detail.get("total_nodes") or 0)
        all_done = total > 0 and completed >= total

        detail.pop("message", None)
        # 刚跑完验证，"结论过期"标记必须清掉，否则永远显示"已过期"
        detail.pop("verify_stale", None)
        # "验证全做了"是独立概念：没有降级原因、且 verified=True 才算全验。
        fully_verified = not result.degraded and bool(result.verified)
        if not result.ok:
            status = "broken"
            first_error = next(
                (e for s in result.stages for e in s.errors), "编译验证未通过"
            )
            detail["message"] = f"手动重新验证未通过：{first_error[:200]}"
        elif not fully_verified:
            # 第五种状态：没编译错误，但有验证缺口（没装 tsc/没做启动验证/
            # 语言不支持）。不能写成 ready，让用户以为"全都验过了"。
            status = "unverified"
            detail["verify_degraded"] = (
                result.degraded[:5] or ["未完成完整验证（部分检查被跳过）"]
            )
            if total == 0:
                detail["message"] = f"人工导入的项目：{result.summary()}"
            else:
                prefix = (
                    "" if all_done
                    else f"半成品：{completed}/{total} 个节点完成，"
                )
                detail["message"] = f"手动重新验证：{prefix}{result.summary()}"
        elif total == 0:
            # 人工上传/导入的项目没有"节点"概念，套用 N/M 会变成"半成品 0/0"
            status = "ready"
            detail["message"] = f"人工导入的项目：{result.summary()}"
        else:
            status = "ready" if all_done else "partial"
            prefix = "" if all_done else f"半成品：{completed}/{total} 个节点完成，"
            # 结论统一取自沙箱：它会区分"编译通过""验了但没验全""压根没验"
            detail["message"] = f"手动重新验证：{prefix}{result.summary()}"
        if not result.ok or fully_verified:
            # 验证未通过或全验通过时清掉旧缺口；unverified 保留缺口原因
            detail.pop("verify_degraded", None)
        detail["verified_at"] = iso_utc(datetime.now(timezone.utc))

        project.verify = result.to_dict()
        project.status = status
        project.status_detail = detail
        await db.commit()
        await db.refresh(project)
        logger.info(
            f"[ProjectVerify] 项目 {project.id[:8]} 手动验证 → {status}（ok={result.ok}）"
        )
        return _to_response(project)
    finally:
        await release_lock(lock_key, lock_token)


@router.get("/{project_id}/download/{file_path:path}")
async def download_project_file(
    project_id: str,
    file_path: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """下载项目内文件（二进制文件不经过文本预览接口）。"""
    user = require_user(request)
    await _get_owned_project(db, project_id, user, action="file:read")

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
    await _get_owned_project(db, project_id, user, action="file:read")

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
    project = await _get_owned_project(db, project_id, user, perm="write", action="file:write")

    # 与上传路径一致的大小上限：写入接口无大小上限，
    # 已认证用户可提交超大 body 打爆内存与磁盘。按字节计数，防止
    # 多字节字符绕过字符数判断。
    content_bytes = len(body.content.encode("utf-8"))
    if content_bytes > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件内容过大，单次写入上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
        )

    # 与上传白名单同源：禁止写入 node_modules 等保留目录（tsc 木马入口），
    # 并拒绝脚本宿主扩展名，避免编辑器变成任意文件落盘通道。
    _check_writable_path(file_path)
    full_path = _safe_project_path(PROJECTS_DIR / project_id, file_path)

    # 覆盖写只按净增量计入配额，避免"编辑一个字"被当成新增整文件
    old_size = 0
    for info in (project.files or []):
        if isinstance(info, dict) and info.get("path") == file_path:
            old_size = int(info.get("size") or 0)
            break
    from app.services import storage_quota

    try:
        await storage_quota.assert_within_quota(
            db, project.owner_id, max(0, content_bytes - old_size)
        )
    except storage_quota.StorageQuotaExceeded as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    full_path.parent.mkdir(parents=True, exist_ok=True)

    # 原子写：先写同目录临时文件再 os.replace。直接 write_text 覆盖时，进程
    # 中断会留下截断文件（磁盘上是一个"语法正确的空文件"或半截内容），
    # 生成链路 execution_engine._write 已是这个模式，这里保持一致。
    def _atomic_write() -> None:
        tmp = full_path.with_name(f".{full_path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(body.content, encoding="utf-8")
            os.replace(tmp, full_path)
        finally:
            tmp.unlink(missing_ok=True)

    await asyncio.to_thread(_atomic_write)

    new_size = await asyncio.to_thread(lambda: full_path.stat().st_size)
    # 行锁 + 强制重读：project.files 是"读-改-写"的 JSON 快照，两个标签页
    # 同时保存不同文件时，后提交者会拿旧快照覆盖前者的条目（磁盘上有、
    # 文件树里没有）。锁住这一行并刷新后再合并，避免丢条目。
    locked = await db.execute(
        select(Project)
        .where(Project.id == project_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    project = locked.scalars().first() or project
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
    # 手动改过文件，"编译验证通过"就不再成立——那是上一版内容的结论。
    # 这里只把结论标记为过期并如实写进提示，不擅自改 status（用户可能只是
    # 改了个注释，立刻把项目打成 broken 会更误导）。
    if project.verify:
        detail = dict(project.status_detail or {})
        detail["verify_stale"] = True
        detail["message"] = (
            "文件已被手动修改，上次验证结论已过期；点「重新验证」刷新结论"
        )
        project.status_detail = detail
    await db.commit()

    return {"path": file_path, "written": True}


@router.delete("/{project_id}")
async def delete_project(project_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="manage", action="project:delete")
    project_dir = _safe_project_path(PROJECTS_DIR, project_id)  # 越界校验放在删库前
    # 审计要在删除对象仍可读时取值：delete + commit 后实例属性已失效
    audit_detail = {"name": project.name, "owner_id": project.owner_id}

    # intents.project_id → projects.id 有外键，直接删项目会触发 ForeignKeyViolation。
    # 先把关联意图解绑（project_id=NULL，保留意图历史），再删项目。
    await db.execute(
        update(Intent).where(Intent.project_id == project_id).values(project_id=None)
    )

    # 先删数据库并提交：DB 是权威数据源。若先删磁盘再删库，DB 删除失败时
    # 文件已被不可逆删除，造成数据丢失与状态不一致。
    await db.delete(project)
    await db.commit()

    await record(
        db,
        actor_id=str(user.get("id") or ""),
        actor_name=str(user.get("username") or ""),
        actor_role=str(user.get("role") or ""),
        action="DELETE project",
        target_type="project",
        target_id=project_id,
        detail=audit_detail,
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )

    # 磁盘清理放在 DB 提交之后，且用 to_thread 避免同步 rmtree 阻塞事件循环。
    # 清理失败只记日志：DB 记录已删除，残留目录只是垃圾，不影响一致性。
    try:
        if project_dir.exists():
            await asyncio.to_thread(shutil.rmtree, project_dir)
    except Exception as e:
        logger.warning(f"[ProjectDelete] 清理项目 {project_id} 磁盘目录失败（DB 已删除）: {e}")

    return {"deleted": project_id}


class TransferBody(BaseModel):
    new_owner_id: str


class AclBody(BaseModel):
    grantee_type: str = "user"
    grantee_id: str
    perm: str = "read"
    # 生效窗口：not_before 之前不生效，expires_at 之后失效
    not_before: str | None = None
    expires_at: str | None = None
    # 操作白名单：为空=该层级下全部操作；非空则只有列出的操作可用
    actions: list[str] | None = None


@router.post("/{project_id}/transfer")
async def transfer_project(
    project_id: str,
    body: TransferBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """项目转交：owner 或管理员把项目所有权移交给指定用户。"""
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="manage", action="project:transfer")
    if not can_access_owned(project.owner_id, user):
        raise HTTPException(status_code=403, detail="仅所有者或管理员可以转交项目")
    from app.models.user import User

    target = (
        await db.execute(select(User).where(User.id == body.new_owner_id))
    ).scalars().first()
    if target is None or target.status != "active":
        raise HTTPException(status_code=400, detail="目标用户不存在或已被禁用")
    # 有在途任务时不允许转交：Task.owner_id 是历史快照，转交瞬间正在跑的
    # 任务仍会把产物写进项目目录，等它结束再移交，避免新旧 owner 交叉写入。
    from app.models.task import Task as _Task

    active = (
        await db.execute(
            select(_Task.id)
            .join(Intent, Intent.id == _Task.intent_id)
            .where(
                Intent.project_id == project.id,
                _Task.status.in_(("pending", "running")),
            )
            .limit(1)
        )
    ).scalars().first()
    if active:
        raise HTTPException(status_code=409, detail="项目有排队或执行中的任务，请先完成或取消后再转交")
    old_owner = project.owner_id
    project.owner_id = body.new_owner_id
    await db.commit()
    await db.refresh(project)
    await record_change(
        db,
        actor=user,
        action="POST project.transfer",
        target_type="project",
        target_id=project.id,
        before={"owner_id": old_owner},
        after={"owner_id": project.owner_id},
        fields=["owner_id"],
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {"project_id": project.id, "owner_id": project.owner_id}


@router.get("/{project_id}/acl")
async def list_project_acl(
    project_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """列出项目 ACL 授权（owner/管理员或持 manage 授权者）。"""
    from app.services import project_acl

    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="read", action="acl:manage")
    if not can_access_owned(project.owner_id, user):
        rows = await project_acl.list_acls(db, project_id)
        granted_manage = any(
            r["grantee_id"] == user.get("id") and r["perm"] == "manage" for r in rows
        )
        if not granted_manage:
            raise HTTPException(status_code=403, detail="需要 manage 权限")
    return {"items": await project_acl.list_acls(db, project_id)}


@router.post("/{project_id}/acl")
async def grant_project_acl(
    project_id: str,
    body: AclBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """给指定用户/角色授权（支持 expires_at 临时授权）。"""
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="manage", action="acl:manage")
    if not can_access_owned(project.owner_id, user):
        raise HTTPException(status_code=403, detail="仅所有者或管理员可以管理授权")
    from datetime import datetime

    from app.core import permissions as perm_matrix
    from app.models.user import User
    from app.services import project_acl

    # 授权对象必须真实存在：grantee_id 是自由字符串，手滑写成角色名或错别字
    # 的后果是"授权给一个不存在的人"；写成合法角色名（如 "user"）则是把项目
    # 开放给该角色下所有人。这两类都要在入口拦住。
    grantee_id = (body.grantee_id or "").strip()
    if not grantee_id:
        raise HTTPException(status_code=400, detail="grantee_id 不能为空")
    if body.grantee_type == "user":
        exists = (
            await db.execute(select(User.id).where(User.id == grantee_id))
        ).first()
        if exists is None:
            raise HTTPException(status_code=400, detail="被授权用户不存在")
    elif body.grantee_type == "role":
        known_roles = set(perm_matrix.ALL_ROLES) | set(perm_matrix.assignable_roles())
        if grantee_id not in known_roles:
            raise HTTPException(status_code=400, detail=f"未知角色: {grantee_id}")

    def _parse_ts(raw: str | None, field: str):
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError as _exc:
            raise HTTPException(status_code=400, detail=f"{field} 需为 ISO 时间格式") from _exc

    expires = _parse_ts(body.expires_at, "expires_at")
    starts = _parse_ts(body.not_before, "not_before")
    try:
        item = await project_acl.grant(
            db,
            project_id,
            body.grantee_type,
            grantee_id,
            body.perm,
            expires,
            actions=body.actions,
            not_before=starts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await record(
        db,
        actor_id=str(user.get("id") or ""),
        actor_name=str(user.get("username") or ""),
        actor_role=str(user.get("role") or ""),
        action="POST project.acl",
        target_type="project",
        target_id=project_id,
        detail={
            "grantee_type": body.grantee_type,
            "grantee_id": body.grantee_id,
            "perm": body.perm,
            "actions": item.get("actions") or [],
            "not_before": body.not_before or "",
            "expires_at": body.expires_at or "",
        },
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return item


@router.delete("/{project_id}/acl/{acl_id}")
async def revoke_project_acl(
    project_id: str,
    acl_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """撤销一条授权。"""
    user = require_user(request)
    project = await _get_owned_project(db, project_id, user, perm="manage", action="acl:manage")
    if not can_access_owned(project.owner_id, user):
        raise HTTPException(status_code=403, detail="仅所有者或管理员可以管理授权")
    from app.services import project_acl

    revoked = await project_acl.revoke(db, project_id, acl_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="授权不存在")
    await record(
        db,
        actor_id=str(user.get("id") or ""),
        actor_name=str(user.get("username") or ""),
        actor_role=str(user.get("role") or ""),
        action="DELETE project.acl",
        target_type="project",
        target_id=project_id,
        detail={"acl_id": acl_id},
        ip=request.client.host if request.client else "",
        request_id=request.headers.get("x-request-id", ""),
    )
    return {"deleted": acl_id}
