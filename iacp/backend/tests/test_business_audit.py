"""业务对象审计留痕：项目与知识条目的字段级变更必须落审计链。"""
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.deps import async_session, engine
from app.core import jwt_keys, redis_client
from app.main import app
from app.models.audit_log import AuditLog
from app.models.project import Project
from app.models.user import User

BASE = "http://testserver"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_between_loops():
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None
    yield
    await engine.dispose()
    redis_client._pool = None
    redis_client._pubsub_pool = None
    redis_client._pubsub = None


@pytest_asyncio.fixture
async def admin_ctx():
    async with async_session() as db:
        admin = (
            await db.execute(select(User).where(User.role == "admin").limit(1))
        ).scalars().first()
        project = (
            await db.execute(
                select(Project).where(Project.name == "audit-tmp-project").limit(1)
            )
        ).scalars().first()
        if project is None:
            project = Project(
                name="audit-tmp-project",
                owner_id=admin.id,
                status="ready",
            )
            db.add(project)
            await db.commit()
            await db.refresh(project)
    headers = {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": admin.id, "type": "access", "role": admin.role})
    }
    return admin, project, headers


async def _latest_audit(target_type: str, target_id: str) -> AuditLog | None:
    async with async_session() as db:
        row = (
            await db.execute(
                select(AuditLog)
                .where(AuditLog.target_type == target_type, AuditLog.target_id == target_id)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(1)
            )
        ).scalars().first()
    return row


@pytest.mark.asyncio
async def test_project_rename_audited_field_diff(admin_ctx):
    admin, project, headers = admin_ctx
    transport = httpx.ASGITransport(app=app)
    new_name = f"audit-renamed-{project.id[:8]}"
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.put(
            f"/api/v1/projects/{project.id}/name",
            json={"name": new_name},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    row = await _latest_audit("project", project.id)
    assert row is not None and row.action == "PUT project.name"
    import json

    changes = json.loads(row.detail)["changes"]
    assert changes["name"]["after"] == new_name
    assert "audit-tmp-project" in (changes["name"]["before"] or "")


@pytest.mark.asyncio
async def test_knowledge_article_delete_audited(admin_ctx):
    admin, _project, headers = admin_ctx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        # 删除不存在的条目：404，不产生审计
        resp = await client.delete("/api/v1/knowledge/articles/no-such-id", headers=headers)
        assert resp.status_code == 404

    row = await _latest_audit("knowledge", "no-such-id")
    assert row is None, "失败删除不应留痕"

    # 造一条再删，验证删除留痕
    from app.models.knowledge import KnowledgeArticle

    async with async_session() as db:
        art = KnowledgeArticle(
            title="audit-e2e-article",
            summary="s",
            content="c",
            tags=[],
            domain="test",
            evidence_ids=[],
            source_count=0,
            owner_id=admin.id,
        )
        db.add(art)
        await db.commit()
        await db.refresh(art)

    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.delete(
            f"/api/v1/knowledge/articles/{art.id}", headers=headers
        )
        assert resp.status_code == 200, resp.text

    row = await _latest_audit("knowledge", art.id)
    assert row is not None and row.action == "DELETE knowledge.article"
    assert row.actor_id == admin.id
    import json

    assert json.loads(row.detail)["title"] == "audit-e2e-article"


@pytest.mark.asyncio
async def test_ontology_concept_create_audited(admin_ctx):
    _admin, _project, headers = admin_ctx
    transport = httpx.ASGITransport(app=app)
    concept_name = f"audit-concept-{__import__('uuid').uuid4().hex[:6]}"
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        resp = await client.post(
            "/api/v1/knowledge/ontology",
            json={"name": concept_name, "definition": "审计测试概念", "domain": "test"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        concept_id = resp.json()["id"]

    row = await _latest_audit("knowledge", concept_id)
    assert row is not None and row.action == "POST knowledge.concept"
    import json

    detail = json.loads(row.detail)
    assert detail["name"] == concept_name
    assert row.actor_role == "admin"


@pytest.mark.asyncio
async def test_knowledge_clear_admin_only(admin_ctx):
    """普通用户清空全库证据层必须 403，管理员放行且留痕。"""
    admin, _project, _headers = admin_ctx
    async with async_session() as db:
        normal = (
            await db.execute(
                select(User).where(User.role != "admin", User.status == "active").limit(1)
            )
        ).scalars().first()
    assert normal is not None
    normal_headers = {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": normal.id, "type": "access", "role": normal.role})
    }
    admin_headers = {
        "Authorization": "Bearer "
        + jwt_keys.encode({"sub": admin.id, "type": "access", "role": "admin"})
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        # 403 前后 evidence 留痕行数不变（历史运行可能已有留痕，不能用"无行"口径）
        from sqlalchemy import func

        async with async_session() as db:
            before = (
                await db.execute(
                    select(func.count()).select_from(AuditLog).where(
                        AuditLog.target_type == "knowledge",
                        AuditLog.target_id == "evidence",
                    )
                )
            ).scalar_one()
        resp = await client.post("/api/v1/knowledge/clear", headers=normal_headers)
        assert resp.status_code == 403, f"普通用户不应能清空全库: {resp.text}"
        async with async_session() as db:
            after = (
                await db.execute(
                    select(func.count()).select_from(AuditLog).where(
                        AuditLog.target_type == "knowledge",
                        AuditLog.target_id == "evidence",
                    )
                )
            ).scalar_one()
        assert after == before, "被拒绝的清空不应留痕（无破坏发生）"

        resp = await client.post("/api/v1/knowledge/clear", headers=admin_headers)
        assert resp.status_code == 200, resp.text
    row = await _latest_audit("knowledge", "evidence")
    assert row is not None and row.action == "POST knowledge.clear"
    assert row.actor_role == "admin"
