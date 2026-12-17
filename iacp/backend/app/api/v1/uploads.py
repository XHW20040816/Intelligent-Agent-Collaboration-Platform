# -*- coding: utf-8 -*-
"""大文件分片上传（断点续传）。

普通 /projects/upload 是单请求上传，50MB 上限；弱网或更大压缩包需要
可恢复的分片通道：
1. POST /uploads/init    —— 声明文件名/总量/分片数，服务端建会话与临时目录；
2. PUT  /uploads/{id}/chunks/{index} —— 逐片上传，单片落盘即确认；
3. GET  /uploads/{id}    —— 查询已收分片（队列恢复/续传依据）；
4. POST /uploads/{id}/complete —— 服务端拼装，做总量、sha256、病毒三重校验，
   zip 自动解压建项目；
5. POST /uploads/{id}/abort —— 放弃并清理临时分片。

安全约束：分片/总量上限、扩展名白名单（复用 projects 的校验）、单片写入
字节计数、整体 sha256 校验、越权访问统一 404。分片 IO 走 asyncio.to_thread。
"""
from __future__ import annotations

import asyncio
import hashlib
import shutil
import uuid
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_user
from app.config import settings
from app.core.paths import uploads_root
from app.core.submit_limits import check_submit_quota
from app.core.time_utils import iso_utc
from app.models.upload_session import UploadSession

router = APIRouter(prefix="/uploads", tags=["uploads"])

# 单片最小/最大尺寸：过小会产生海量请求，过大会占用过多内存
MIN_CHUNK_SIZE = 256 * 1024


def _chunks_dir(session_id: str) -> Path:
    d = uploads_root() / "chunks" / session_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _session_dir_size(session_id: str) -> int:
    return sum(p.stat().st_size for p in _chunks_dir(session_id).glob("*") if p.is_file())


def _to_response(s: UploadSession) -> dict:
    received = sorted(s.received_chunks or [])
    return {
        "id": s.id,
        "filename": s.filename,
        "total_size": s.total_size,
        "total_chunks": s.total_chunks,
        "chunk_size": s.chunk_size,
        "expected_sha256": s.expected_sha256,
        "received_chunks": received,
        "received_count": len(received),
        "status": s.status,
        "project_id": s.project_id,
        "last_error": s.last_error,
        "created_at": iso_utc(s.created_at),
        "updated_at": iso_utc(s.updated_at),
    }


async def _get_owned_session(
    db: AsyncSession,
    session_id: str,
    user: dict,
    *,
    for_update: bool = False,
) -> UploadSession:
    stmt = select(UploadSession).where(UploadSession.id == session_id)
    if for_update:
        # 分片并发上传时串行化对 received_chunks 的读改写，避免后提交者
        # 用旧数组覆盖掉其它分片刚登记的下标。
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    session = result.scalar_one_or_none()
    if not session or session.owner_id != user["id"]:
        # 不区分"不存在"与"不是你的"，避免泄露他人会话
        raise HTTPException(status_code=404, detail="上传会话不存在")
    return session


class UploadInitRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    total_size: int = Field(gt=0)
    total_chunks: int = Field(gt=0)
    chunk_size: int = Field(gt=0)
    sha256: str = Field(default="", max_length=64)


@router.post("/init", status_code=201)
async def init_upload(body: UploadInitRequest, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    # 每个会话都会建临时目录并占用磁盘，先按用户限流，防止无限 init 打满卷。
    await check_submit_quota(user["id"], "upload")

    # 扩展名白名单与 projects 上传保持一致；zip 由 complete 阶段解压校验
    from app.api.v1.projects import _check_archive_member

    if not body.filename.lower().endswith(".zip"):
        _check_archive_member(body.filename)

    if body.total_size > settings.upload_session_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，分片上传上限 {settings.upload_session_max_bytes // (1024 * 1024)}MB",
        )
    if body.total_chunks > settings.upload_max_chunks:
        raise HTTPException(
            status_code=400,
            detail=f"分片数过多（上限 {settings.upload_max_chunks}），请增大单片尺寸",
        )
    if not MIN_CHUNK_SIZE <= body.chunk_size <= settings.upload_chunk_max_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"单片大小需在 {MIN_CHUNK_SIZE // 1024}KB ~ "
                   f"{settings.upload_chunk_max_bytes // (1024 * 1024)}MB 之间",
        )
    # 分片数与总量一致性：最后一片允许不满，其余必须满片
    expected_chunks = (body.total_size + body.chunk_size - 1) // body.chunk_size
    if expected_chunks != body.total_chunks:
        raise HTTPException(
            status_code=400,
            detail=f"分片数不一致：按单片 {body.chunk_size} 字节应为 {expected_chunks} 片",
        )

    # 分片目录同样占共享卷：按声明总量计入用户配额，避免"只 init 不 complete"
    # 或大量并发会话把卷写满。进行中的会话在 complete/abort 后释放额度。
    from app.services import storage_quota

    try:
        # 与 used_bytes 同口径：声明量 + 单片上限（末片可能顶到上限）
        await storage_quota.assert_within_quota(
            db,
            user["id"],
            body.total_size + max(0, int(settings.upload_chunk_max_bytes or 0)),
        )
    except storage_quota.StorageQuotaExceeded as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    session = UploadSession(
        id=str(uuid.uuid4()),
        owner_id=user["id"],
        filename=body.filename.strip(),
        total_size=body.total_size,
        total_chunks=body.total_chunks,
        chunk_size=body.chunk_size,
        expected_sha256=body.sha256.lower().strip(),
        received_chunks=[],
        status="uploading",
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return _to_response(session)


@router.put("/{session_id}/chunks/{index}")
async def upload_chunk(
    session_id: str,
    index: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = require_user(request)
    session = await _get_owned_session(db, session_id, user, for_update=True)
    if session.status != "uploading":
        raise HTTPException(status_code=409, detail=f"会话状态为 {session.status}，不能再传分片")
    if not 0 <= index < session.total_chunks:
        raise HTTPException(status_code=400, detail=f"分片索引越界（0 ~ {session.total_chunks - 1}）")

    # 流式读取并在超限瞬间停止：直接 await request.body() 会把整个请求体先
    # 读进内存再判大小，裸跑后端（无 nginx client_max_body_size 兜底）时
    # 单个超大请求即可打满内存。
    parts: list[bytes] = []
    received_bytes = 0
    limit = settings.upload_chunk_max_bytes
    async for piece in request.stream():
        received_bytes += len(piece)
        if received_bytes > limit:
            raise HTTPException(status_code=413, detail="单片超过大小上限")
        parts.append(piece)
    body = b"".join(parts)
    if not body:
        raise HTTPException(status_code=400, detail="分片内容为空")
    is_last = index == session.total_chunks - 1
    if not is_last and len(body) != session.chunk_size:
        raise HTTPException(
            status_code=400,
            detail=f"非末片分片大小应为 {session.chunk_size} 字节，实际 {len(body)}",
        )

    # 可选单片校验：客户端带 X-Chunk-Sha256 时强校验
    client_digest = (request.headers.get("x-chunk-sha256") or "").lower().strip()
    actual_digest = hashlib.sha256(body).hexdigest()
    if client_digest and client_digest != actual_digest:
        raise HTTPException(status_code=400, detail="分片 sha256 校验失败，请重传该片")

    path = _chunks_dir(session_id) / f"{index:06d}.part"
    await asyncio.to_thread(path.write_bytes, body)

    received = set(session.received_chunks or [])
    received.add(index)
    session.received_chunks = sorted(received)
    await db.commit()
    return {
        "index": index,
        "sha256": actual_digest,
        "received_count": len(session.received_chunks),
        "total_chunks": session.total_chunks,
    }


@router.get("/{session_id}")
async def upload_status(session_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user = require_user(request)
    session = await _get_owned_session(db, session_id, user)
    return _to_response(session)


def _assemble(session: UploadSession) -> Path:
    """拼装分片并校验总量与哈希（线程池中执行）。"""
    cdir = _chunks_dir(session.id)
    parts = sorted(cdir.glob("*.part"))
    if len(parts) != session.total_chunks:
        raise HTTPException(status_code=400, detail="分片不完整，无法拼装")
    final = cdir / "assembled.bin"
    digest = hashlib.sha256()
    total = 0
    with open(final, "wb") as out:
        for p in parts:
            data = p.read_bytes()
            digest.update(data)
            total += len(data)
            out.write(data)
    if total != session.total_size:
        final.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail=f"拼装后大小 {total} 与声明 {session.total_size} 不一致",
        )
    if session.expected_sha256 and digest.hexdigest() != session.expected_sha256:
        final.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="整文件 sha256 校验失败")
    return final


@router.post("/{session_id}/complete")
async def complete_upload(session_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    from app.api.v1.projects import (
        PROJECTS_DIR,
        _check_archive_member,
        _extract_zip_to_dir,
        _safe_project_path,
    )
    from app.core.redis_client import acquire_lock, release_lock
    from app.core.virus_scan import ScannerUnavailable, VirusFound, scan_file
    from app.models.project import Project

    user = require_user(request)
    # 会话级锁：两次并发 complete 都通过 status 检查后会各建一个项目目录。
    # 锁把"检查 → 落盘 → 建项目 → 改状态"串成原子序列，finally 保证任何路径放锁。
    lock_key = f"upload:complete:{session_id}"
    lock_token = await acquire_lock(lock_key, ttl_seconds=300, retry_times=0)
    if lock_token is None:
        raise HTTPException(status_code=409, detail="该上传会话正在完成中，请稍后再试")

    try:
        session = await _get_owned_session(db, session_id, user)
        if session.status != "uploading":
            raise HTTPException(status_code=409, detail=f"会话状态为 {session.status}")
        if len(session.received_chunks or []) != session.total_chunks:
            raise HTTPException(status_code=400, detail="分片不完整，请先补齐缺片")

        try:
            final = await asyncio.to_thread(_assemble, session)
        except HTTPException:
            session.status = "uploading"
            session.last_error = "分片拼装或校验失败"
            await db.commit()
            raise

        # 病毒扫描：检出/扫描器不可用都拒绝，与普通上传语义一致
        try:
            await scan_file(session.filename, final)
        except VirusFound as _exc:
            session.status = "aborted"
            session.last_error = "检出恶意内容"
            await db.commit()
            await asyncio.to_thread(shutil.rmtree, _chunks_dir(session.id), True)
            raise HTTPException(status_code=400, detail=f"文件 {session.filename} 检出恶意内容，已拒绝") from _exc
        except ScannerUnavailable as exc:
            session.last_error = f"扫描器不可用: {exc}"
            await db.commit()
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        # 建项目：zip 解压，普通文件直接落盘（与 /projects/upload 同语义）
        project_id = str(uuid.uuid4())
        project_dir = PROJECTS_DIR / project_id
        project_dir.mkdir(parents=True, exist_ok=True)
        try:
            if session.filename.lower().endswith(".zip"):
                zip_path = _safe_project_path(project_dir, session.filename)
                # 与 /projects/upload 一致：filename 可能带目录（src/a.zip），
                # 缺父目录会让 copyfile 抛 FileNotFoundError → 500。
                await asyncio.to_thread(zip_path.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(lambda: shutil.copyfile(final, zip_path))
                try:
                    file_infos = await asyncio.to_thread(_extract_zip_to_dir, zip_path, project_dir)
                except zipfile.BadZipFile as _exc:
                    raise HTTPException(status_code=400, detail="无效的 zip 文件") from _exc
                finally:
                    await asyncio.to_thread(lambda: zip_path.unlink(missing_ok=True))
                project_name = session.filename[:-4]
            else:
                _check_archive_member(session.filename)
                dest = _safe_project_path(project_dir, session.filename)
                await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(lambda: shutil.copyfile(final, dest))
                # 落库路径取自磁盘上的实际相对路径（统一 /），不用原始 filename：
                # 后者可能带 ./、\ 或大小写差异，与解压/读取接口拼出的路径不一致。
                rel_path = dest.relative_to(project_dir).as_posix()
                file_infos = [{"path": rel_path, "size": dest.stat().st_size}]
                project_name = Path(session.filename).name
        except Exception:
            await asyncio.to_thread(shutil.rmtree, project_dir, True)
            raise

        actual_total = sum(f["size"] for f in file_infos)
        # init 时已按"声明量 + 单片上限"占额。这里只补超出声明量的部分：
        # zip 会话声明的是压缩包大小，解压后可能膨胀一个量级，不补就会让
        # "小 zip、大解压"绕过配额。
        reserved = int(session.total_size or 0) + max(
            0, int(settings.upload_chunk_max_bytes or 0)
        )
        from app.services import storage_quota

        try:
            await storage_quota.assert_within_quota(
                db, user["id"], max(0, actual_total - reserved)
            )
        except storage_quota.StorageQuotaExceeded as exc:
            await asyncio.to_thread(shutil.rmtree, project_dir, True)
            raise HTTPException(status_code=413, detail=str(exc)) from exc

        project = Project(
            id=project_id,
            name=project_name,
            description=f"分片上传：{session.filename}",
            owner_id=user["id"],
            files=file_infos,
            file_count=len(file_infos),
            total_size=actual_total,
        )
        db.add(project)
        session.status = "completed"
        session.project_id = project_id
        session.last_error = ""
        await db.commit()
        await db.refresh(project)
        await db.refresh(session)

        # 清理临时分片（含拼装文件）
        await asyncio.to_thread(shutil.rmtree, _chunks_dir(session.id), True)
        logger.info(f"[Upload] 分片上传完成 {session.filename} -> 项目 {project_id}")
        return {"session": _to_response(session), "project_id": project_id}
    finally:
        await release_lock(lock_key, lock_token)


@router.post("/{session_id}/abort")
async def abort_upload(session_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    from app.core.redis_client import acquire_lock, release_lock

    user = require_user(request)
    # 与 complete 共用同一把会话锁：否则 abort 可以在 complete 已经拼装、
    # 即将建项目的窗口里把状态改成 aborted，最后出现"已放弃但项目已创建"。
    lock_key = f"upload:complete:{session_id}"
    lock_token = await acquire_lock(lock_key, ttl_seconds=60, retry_times=1)
    if lock_token is None:
        raise HTTPException(status_code=409, detail="该上传会话正在完成中，请稍后再试")
    try:
        session = await _get_owned_session(db, session_id, user)
        if session.status == "completed":
            raise HTTPException(status_code=409, detail="会话已完成，不能放弃")
        session.status = "aborted"
        await db.commit()
        await asyncio.to_thread(shutil.rmtree, _chunks_dir(session.id), True)
        return {"id": session_id, "status": "aborted"}
    finally:
        await release_lock(lock_key, lock_token)
