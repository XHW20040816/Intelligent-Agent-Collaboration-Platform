"""分片上传（断点续传）：init/chunk/complete/abort 全流程与安全边界。"""
from __future__ import annotations

import hashlib
import shutil
import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.deps import async_session, engine
from app.core import jwt_keys, redis_client
from app.main import app
from app.models.project import Project
from app.models.user import User

BASE = "http://testserver"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    from app.core.redis_client import get_redis

    # 进入用例前先丢弃上一个测试文件事件循环上的残留连接，
    # 否则共享 engine 的池化连接带旧 loop 的 asyncpg 协议对象，pre-ping 报错
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


async def _token_for(user: User) -> dict:
    return {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": user.id, "type": "access", "role": user.role})
    }


async def _admin_headers() -> dict:
    async with async_session() as db:
        admin = (
            await db.execute(select(User).where(User.role == "admin").limit(1))
        ).scalars().first()
    assert admin is not None
    return await _token_for(admin)


def _cleanup_project(project_id: str) -> None:
    project_dir = (
        Path(__file__).resolve().parents[1] / "uploads" / "projects" / project_id
    )
    if project_dir.exists():
        shutil.rmtree(project_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_chunked_upload_zip_roundtrip(monkeypatch):
    """分片上传 zip → complete 自动解压建项目。"""
    import zipfile
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app/main.py", "print('chunked hello')\n")
        zf.writestr("README.md", "# demo\n")
    payload = buf.getvalue()

    # 真实切片：非末片长度必须等于 chunk_size，末片允许不满（不填充）
    chunk_size = 256 * 1024
    chunks = [payload[i:i + chunk_size] for i in range(0, len(payload), chunk_size)]
    total_chunks = len(chunks)
    total_size = len(payload)

    headers = await _admin_headers()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        init = await client.post(
            "/api/v1/uploads/init",
            headers=headers,
            json={
                "filename": "chunked-demo.zip",
                "total_size": total_size,
                "total_chunks": total_chunks,
                "chunk_size": chunk_size,
                "sha256": hashlib.sha256(payload).hexdigest(),
            },
        )
        assert init.status_code == 201, init.text
        session_id = init.json()["id"]

        for index, part in enumerate(chunks):
            resp = await client.put(
                f"/api/v1/uploads/{session_id}/chunks/{index}",
                headers=headers,
                content=part,
            )
            assert resp.status_code == 200, resp.text

        done = await client.post(
            f"/api/v1/uploads/{session_id}/complete", headers=headers
        )
        assert done.status_code == 200, done.text
        project_id = done.json()["project_id"]
        assert done.json()["session"]["status"] == "completed"

        try:
            proj = await client.get(f"/api/v1/projects/{project_id}", headers=headers)
            assert proj.status_code == 200
            paths = {f["path"] for f in proj.json()["files"]}
            assert "app/main.py" in paths
        finally:
            await client.delete(f"/api/v1/projects/{project_id}", headers=headers)
            _cleanup_project(project_id)


@pytest.mark.asyncio
async def test_chunked_upload_sha256_mismatch_rejected():
    """整文件 sha256 不一致：complete 拒绝，会话保留可续传。"""
    payload = b"mismatch-body" + b"\0" * (300 * 1024)
    chunk_size = 256 * 1024
    headers = await _admin_headers()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        init = await client.post(
            "/api/v1/uploads/init",
            headers=headers,
            json={
                "filename": "mismatch.txt",
                "total_size": len(payload),
                "total_chunks": 2,
                "chunk_size": chunk_size,
                "sha256": "0" * 64,
            },
        )
        session_id = init.json()["id"]
        for index in range(2):
            part = payload[: chunk_size] if index == 0 else payload[chunk_size:]
            resp = await client.put(
                f"/api/v1/uploads/{session_id}/chunks/{index}",
                headers=headers,
                content=part,
            )
            assert resp.status_code == 200
        done = await client.post(f"/api/v1/uploads/{session_id}/complete", headers=headers)
        assert done.status_code == 400
        assert "sha256" in done.json()["detail"]

        status = await client.get(f"/api/v1/uploads/{session_id}", headers=headers)
        assert status.status_code == 200
        # 校验失败仍可补传/重传（未进入 completed）
        assert status.json()["status"] == "uploading"
        await client.post(f"/api/v1/uploads/{session_id}/abort", headers=headers)


@pytest.mark.asyncio
async def test_chunk_upload_cannot_resume_others_session():
    """别人的会话统一 404，不泄露存在性。"""
    headers = await _admin_headers()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        fake_id = str(uuid.uuid4())
        resp = await client.get(f"/api/v1/uploads/{fake_id}", headers=headers)
        assert resp.status_code == 404
        put = await client.put(
            f"/api/v1/uploads/{fake_id}/chunks/0", headers=headers, content=b"x"
        )
        assert put.status_code == 404


@pytest.mark.asyncio
async def test_chunk_size_inconsistent_rejected():
    """分片数与总量/单片不一致时 init 直接拒绝。"""
    headers = await _admin_headers()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        bad = await client.post(
            "/api/v1/uploads/init",
            headers=headers,
            json={
                "filename": "bad.zip",
                "total_size": 1024 * 1024,
                "total_chunks": 5,
                "chunk_size": 256 * 1024,
            },
        )
        assert bad.status_code == 400
