"""分片上传全链路与边界覆盖。"""
from __future__ import annotations

import io
import uuid
import zipfile

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.db import async_session, engine
from app.main import app

BASE = "http://testserver"
CHUNK = 262144


def _u(prefix: str = "covu") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _device_headers() -> dict:
    return {"X-Device-Id": f"covu-{uuid.uuid4().hex}"}


def _make_client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, follow_redirects=True)


async def _login(client, username, password):
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=_device_headers(),
    )
    assert resp.status_code == 200, resp.text


@pytest_asyncio.fixture
async def demo_client(seed_users):
    async with _make_client() as client:
        await _login(client, "demo_user", "Demo@12345")
        yield client
    await engine.dispose()


@pytest_asyncio.fixture
async def admin_client(seed_users):
    async with _make_client() as client:
        await _login(client, "admin", "Admin@12345")
        yield client
    await engine.dispose()


async def _purge(model_cls, *conditions):
    async with async_session() as db:
        await db.execute(delete(model_cls).where(*conditions))
        await db.commit()


def _patch_common(monkeypatch):
    import app.core.virus_scan as virus_scan
    import app.services.storage_quota as quota

    async def _no_quota(*args, **kwargs):
        return None

    async def _no_scan(filename, path):
        return None

    monkeypatch.setattr(quota, "assert_within_quota", _no_quota)
    monkeypatch.setattr(virus_scan, "scan_file", _no_scan)
    import app.api.v1.uploads as uploads_mod

    async def _no_submit(*args, **kwargs):
        return None

    monkeypatch.setattr(uploads_mod, "check_submit_quota", _no_submit)


async def _init(client, filename: str, data: bytes) -> str:
    resp = await client.post(
        "/api/v1/uploads/init",
        json={
            "filename": filename,
            "total_size": len(data),
            "total_chunks": 1,
            "chunk_size": CHUNK,
        },
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]
    chunk = await client.put(
        f"/api/v1/uploads/{session_id}/chunks/0", content=data
    )
    assert chunk.status_code == 200, chunk.text
    return session_id


@pytest.mark.asyncio
async def test_chunked_upload_plain_file_success(demo_client, admin_client, seed_users, monkeypatch):
    from app.models.project import Project
    from app.models.upload_session import UploadSession

    _patch_common(monkeypatch)
    payload = b"print('chunked')\n" * 10
    session_id = await _init(demo_client, "chunked.py", payload)
    project_id = None
    try:
        status_resp = await demo_client.get(f"/api/v1/uploads/{session_id}")
        assert status_resp.status_code == 200
        assert status_resp.json()["received_count"] == 1

        # 他人不可见
        assert (
            await admin_client.get(f"/api/v1/uploads/{session_id}")
        ).status_code == 404

        done = await demo_client.post(f"/api/v1/uploads/{session_id}/complete")
        assert done.status_code == 200, done.text
        body = done.json()
        project_id = body["project_id"]
        assert body["session"]["status"] == "completed"

        # 完成后不能中止
        assert (
            await demo_client.post(f"/api/v1/uploads/{session_id}/abort")
        ).status_code == 409
    finally:
        await _purge(UploadSession, UploadSession.id == session_id)
        if project_id:
            await _purge(Project, Project.id == project_id)


@pytest.mark.asyncio
async def test_chunked_upload_zip_success(demo_client, seed_users, monkeypatch):
    from app.models.project import Project
    from app.models.upload_session import UploadSession

    _patch_common(monkeypatch)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("src/main.py", "print(1)\n")
        zf.writestr("README.md", "# hi\n")
    session_id = await _init(demo_client, "bundle.zip", buf.getvalue())
    project_id = None
    try:
        done = await demo_client.post(f"/api/v1/uploads/{session_id}/complete")
        assert done.status_code == 200, done.text
        project_id = done.json()["project_id"]
        async with async_session() as db:
            project = await db.get(Project, project_id)
            paths = {f["path"] for f in project.files}
        assert "src/main.py" in paths and "README.md" in paths
    finally:
        await _purge(UploadSession, UploadSession.id == session_id)
        if project_id:
            await _purge(Project, Project.id == project_id)


@pytest.mark.asyncio
async def test_chunked_upload_guards(demo_client, seed_users, monkeypatch):
    from app.models.upload_session import UploadSession

    _patch_common(monkeypatch)
    assert (
        await demo_client.get(f"/api/v1/uploads/{uuid.uuid4().hex}")
    ).status_code == 404

    # 会话状态变为 aborted 后：不能再传分片/完成
    session_id = await _init(demo_client, "aborted.py", b"x" * 10)
    try:
        assert (
            await demo_client.post(f"/api/v1/uploads/{session_id}/abort")
        ).status_code == 200
        assert (
            await demo_client.put(
                f"/api/v1/uploads/{session_id}/chunks/0", content=b"x"
            )
        ).status_code == 409
        assert (
            await demo_client.post(f"/api/v1/uploads/{session_id}/complete")
        ).status_code == 409
    finally:
        await _purge(UploadSession, UploadSession.id == session_id)

    # 分片不完整：complete 直接 400
    init = await demo_client.post(
        "/api/v1/uploads/init",
        json={
            "filename": "incomplete.py",
            "total_size": CHUNK + 10,
            "total_chunks": 2,
            "chunk_size": CHUNK,
        },
    )
    assert init.status_code == 201, init.text
    assert init.json()["total_chunks"] == 2
    sid = init.json()["id"]
    try:
        assert (
            await demo_client.put(f"/api/v1/uploads/{sid}/chunks/5", content=b"x")
        ).status_code == 400
        assert (
            await demo_client.post(f"/api/v1/uploads/{sid}/complete")
        ).status_code == 400
    finally:
        await _purge(UploadSession, UploadSession.id == sid)

    # init 参数校验
    for body in (
        {
            "filename": "a.py",
            "total_size": 10,
            "total_chunks": 1,
            "chunk_size": 1024,
        },
        {
            "filename": "a.exe",
            "total_size": 10,
            "total_chunks": 1,
            "chunk_size": CHUNK,
        },
        {
            "filename": "a.py",
            "total_size": 10,
            "total_chunks": 3,
            "chunk_size": CHUNK,
        },
    ):
        assert (await demo_client.post("/api/v1/uploads/init", json=body)).status_code == 400
