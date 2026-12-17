"""补齐 app/core 杂项模块的行覆盖率。

约束：不修改 app/ 业务代码；不访问真实外网/LLM/Docker/Neo4j；
数据库使用独立测试库（由 TEST_DATABASE_URL 指定），文件系统用 tmp_path。
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.base import Base
from app.models.intent import Intent
from app.models.knowledge import KnowledgeArticle
from app.models.ontology import OntologyConcept
from app.models.project import Project
from app.models.task import SubTask, Task

_TABLES = [
    Task.__table__,
    SubTask.__table__,
    Intent.__table__,
    Project.__table__,
    OntologyConcept.__table__,
    KnowledgeArticle.__table__,
]


# ═══════════════════════════════════════════════════════════════════
# 通用夹具 / 工具
# ═══════════════════════════════════════════════════════════════════

@pytest_asyncio.fixture
async def sqlite_db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'cov_misc.db'}", poolclass=NullPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=_TABLES))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, Session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db(sqlite_db):
    _engine, Session = sqlite_db
    async with Session() as session:
        yield session


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _Scalars(self._rows)

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


@contextlib.contextmanager
def null_lock(*args, **kwargs):
    yield


# ═══════════════════════════════════════════════════════════════════
# app.core.project_files
# ═══════════════════════════════════════════════════════════════════

from app.core import project_files as pf


def test_safe_project_path_rejects_protected_and_traversal(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    assert pf._safe_project_path(root, "src/main.py") == (root / "src/main.py").resolve()
    assert pf._safe_project_path(root, "\\src\\main.py") == (root / "src/main.py").resolve()
    with pytest.raises(ValueError):
        pf._safe_project_path(root, "node_modules/x.js")
    with pytest.raises(ValueError):
        pf._safe_project_path(root, "../escape.py")


@pytest.mark.asyncio
async def test_resolve_project_dir(db):
    task = Task(intent_id=None)
    db.add(task)
    await db.commit()
    assert await pf._resolve_project_dir(db, task.id) is None
    assert await pf._resolve_project_dir(db, "missing") is None

    intent = Intent(user_input="x", project_id=None)
    db.add(intent)
    await db.commit()
    task2 = Task(intent_id=intent.id)
    db.add(task2)
    await db.commit()
    assert await pf._resolve_project_dir(db, task2.id) is None

    project = Project(name="p")
    db.add(project)
    await db.commit()
    intent2 = Intent(user_input="y", project_id=project.id)
    db.add(intent2)
    await db.commit()
    task3 = Task(intent_id=intent2.id)
    db.add(task3)
    await db.commit()
    assert await pf._resolve_project_dir(db, task3.id) == pf.PROJECTS_DIR / project.id


@pytest.mark.asyncio
async def test_load_existing_project_files(db, tmp_path, monkeypatch):
    monkeypatch.setattr(pf, "PROJECTS_DIR", tmp_path)
    assert await pf._load_existing_project_files(db, "t", []) == {}

    project = Project(name="p")
    db.add(project)
    await db.commit()
    intent = Intent(user_input="x", project_id=project.id)
    db.add(intent)
    await db.commit()
    task = Task(intent_id=intent.id)
    db.add(task)
    await db.commit()

    # 目录不存在
    assert await pf._load_existing_project_files(db, task.id, ["a.py"]) == {}

    pdir = tmp_path / project.id
    pdir.mkdir()
    (pdir / "a.py").write_text("print(1)", encoding="utf-8")
    (pdir / "bad.py").write_bytes(b"\xff\xfe")
    out = await pf._load_existing_project_files(db, task.id, ["a.py", "../x", "bad.py", "missing.py"])
    assert out == {"a.py": "print(1)"}

    out2 = await pf._load_existing_project_files(db, task.id, ["a.py"], max_total=1)
    assert out2 == {}


@pytest.mark.asyncio
async def test_project_inventory(db, tmp_path, monkeypatch):
    monkeypatch.setattr(pf, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(pf, "PROJECTS_DIR", tmp_path)
    project = Project(name="p")
    db.add(project)
    await db.commit()
    intent = Intent(user_input="x", project_id=project.id)
    db.add(intent)
    await db.commit()
    task = Task(intent_id=intent.id)
    db.add(task)
    await db.commit()

    assert await pf._project_inventory(db, task.id) == []

    pdir = tmp_path / project.id
    (pdir / "node_modules").mkdir(parents=True)
    (pdir / "src").mkdir()
    (pdir / "src" / "a.py").write_text("x", encoding="utf-8")
    (pdir / "skip.tmp").write_text("x", encoding="utf-8")
    (pdir / "skip.pyc").write_bytes(b"x")
    (pdir / "node_modules" / "n.js").write_text("x", encoding="utf-8")
    inv = await pf._project_inventory(db, task.id, limit=10)
    assert "src/a.py" in inv and "node_modules/n.js" not in inv
    limited = await pf._project_inventory(db, task.id, limit=1)
    assert len(limited) == 1

    import os as _os
    monkeypatch.setattr(_os, "walk", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert await pf._project_inventory(db, task.id) == []


def test_auto_project_name_variants():
    assert pf._auto_project_name(SimpleNamespace(user_input="", id="abcdef12345")) == "任务abcdef12"
    long = "x" * 50
    assert pf._auto_project_name(SimpleNamespace(user_input=long + "\nsecond", id="i")) == "x" * 24
    assert pf._auto_project_name(SimpleNamespace(user_input="   \n  x", id="i")) == "x"
    assert pf._auto_project_name(SimpleNamespace(user_input="\n\n", id="abcdef12345")) == "任务abcdef12"


@pytest.mark.asyncio
async def test_resolve_or_create_project_variants(db, monkeypatch):
    existing_project = Project(name="已存在")
    db.add(existing_project)
    await db.commit()

    intent = Intent(user_input="需求", project_id=existing_project.id)
    db.add(intent)
    await db.commit()
    assert (await pf._resolve_or_create_project(db, intent)).id == existing_project.id

    # 关联项目已不存在 → 重新创建
    intent2 = Intent(user_input="需求2", project_id="missing-proj")
    db.add(intent2)
    await db.commit()
    p2 = await pf._resolve_or_create_project(db, intent2, fallback_owner_id="u1")
    assert intent2.project_id == p2.id and p2.owner_id == "u1"

    # 派生项目已存在 → 复用
    import hashlib

    intent3 = Intent(user_input="需求3")
    db.add(intent3)
    await db.commit()
    pid = "proj_" + hashlib.sha1(intent3.id.encode("utf-8")).hexdigest()[:16]
    db.add(Project(id=pid, name="派生项目"))
    await db.commit()
    p4 = await pf._resolve_or_create_project(db, intent3)
    assert p4.id == pid and intent3.project_id == pid


@pytest.mark.asyncio
async def test_resolve_or_create_project_integrity_error(monkeypatch):
    class FakeDB:
        def __init__(self, rows):
            self.rows = list(rows)

        async def execute(self, stmt):
            return _Result([self.rows.pop(0)])

        def add(self, obj):
            self.added = obj

        async def flush(self):
            raise IntegrityError("stmt", {}, Exception("dup"))

        async def rollback(self):
            self.rolled = True

        async def commit(self):
            self.committed = True

    existing = Project(name="p")
    fake = FakeDB([existing])
    intent = Intent(user_input="n")
    intent.id = "intent-1"
    out = await pf._resolve_or_create_project(fake, intent)
    assert out is existing and intent.project_id == existing.id

    fake2 = FakeDB([None, existing])
    intent2 = Intent(user_input="n2")
    intent2.id = "intent-2"
    out2 = await pf._resolve_or_create_project(fake2, intent2)
    assert out2 is existing and intent2.project_id == existing.id

    fake3 = FakeDB([None, None])
    intent3 = Intent(user_input="n3")
    intent3.id = "intent-3"
    with pytest.raises(IntegrityError):
        await pf._resolve_or_create_project(fake3, intent3)


def test_project_lock_outside_loop(monkeypatch):
    monkeypatch.setattr(
        pf.asyncio, "get_running_loop", lambda: (_ for _ in ()).throw(RuntimeError())
    )
    lock = pf._project_lock("p1")
    assert lock is pf._project_lock("p1")

    # 超过 256 条时清理其它事件循环的旧条目
    pf._project_locks.clear()
    for i in range(300):
        pf._project_locks[(i + 2, f"old{i}")] = object()
    pf._project_lock("fresh")
    assert len(pf._project_locks) == 1
    pf._project_locks.clear()


@pytest.mark.asyncio
async def test_project_write_lease(monkeypatch):
    async def fake_acquire(*a, **k):
        return "tok"

    released = {}

    async def fake_release(name, tok):
        released["name"] = name

    monkeypatch.setattr(pf, "acquire_lock", fake_acquire)
    monkeypatch.setattr(pf, "release_lock", fake_release)
    async with pf._project_write_lease("p1"):
        pass
    assert released["name"] == "project:write:p1"

    async def fail_acquire(*a, **k):
        raise RuntimeError("redis down")

    monkeypatch.setattr(pf, "acquire_lock", fail_acquire)
    async with pf._project_write_lease("p2"):
        pass

    async def none_acquire(*a, **k):
        return None

    monkeypatch.setattr(pf, "acquire_lock", none_acquire)
    async with pf._project_write_lease("p3"):
        pass


def test_write_manifest(tmp_path):
    pf._write_manifest(tmp_path, {"a": 1})
    assert json.loads((tmp_path / ".iacp" / "manifest.json").read_text(encoding="utf-8")) == {"a": 1}

    blocker = tmp_path / "file_as_dir"
    blocker.write_text("x", encoding="utf-8")
    pf._write_manifest(blocker, {"a": 1})


def test_missing_entry_files(tmp_path):
    (tmp_path / "main.py").write_text("x", encoding="utf-8")
    spec = {"entry_points": ["main.py", 123, "main.py", "app.py"]}
    missing, owners = pf._missing_entry_files([], tmp_path, spec)
    assert missing == ["app.py"] and owners == []

    st = SimpleNamespace(
        input_data={"files": ["app.py"]}, node_id="n1", id="i1"
    )
    st2 = SimpleNamespace(input_data={"files": [1, "app.py"]}, node_id=None, id="i2")
    missing, owners = pf._missing_entry_files([st, st2], tmp_path, spec)
    assert owners == ["n1", "i2"]

    assert pf._missing_entry_files([], tmp_path, {}) == ([], [])
    # 全部入口都存在 → 空
    assert pf._missing_entry_files([], tmp_path, {"entry_points": ["main.py"]}) == ([], [])

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            pf.Path, "is_file", lambda self: (_ for _ in ()).throw(OSError())
        )
        missing, _ = pf._missing_entry_files([], tmp_path, {"entry_points": ["a.py"]})
        assert missing == ["a.py"]
    finally:
        monkeypatch.undo()


# ═══════════════════════════════════════════════════════════════════
# app.core.ontology
# ═══════════════════════════════════════════════════════════════════

from app.core import ontology as onto


def test_parse_json_ontology():
    assert onto._parse_json('{"a": 1}') == {"a": 1}
    assert onto._parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(json.JSONDecodeError):
        onto._parse_json("bad")


def test_enrich_concept():
    c = OntologyConcept(name="n", definition="", synonyms=["a"], domain="")
    onto._enrich_concept(c, "定义", ["a", "b"], "web")
    assert c.definition == "定义" and set(c.synonyms) == {"a", "b"} and c.domain == "web"
    onto._enrich_concept(c, "x", None, "y")
    assert c.definition == "定义" and c.domain == "web"


@pytest.mark.asyncio
async def test_upsert_concept_fast_and_new(db):
    c1 = await onto._upsert_concept(db, "c1", "d1", ["s"], "web")
    await db.commit()
    c2 = await onto._upsert_concept(db, "c1", "d2", ["s2"], "db")
    assert c1.id == c2.id


@pytest.mark.asyncio
async def test_upsert_concept_integrity_fallback():
    class Nested:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeDB:
        def __init__(self, second=None, fail_flush_times=99):
            self.calls = 0
            self.second = second
            self.fail_flush_times = fail_flush_times

        async def execute(self, stmt):
            self.calls += 1
            if self.calls == 1:
                return _Result([])
            return _Result([self.second] if self.second is not None else [])

        def begin_nested(self):
            return Nested()

        def add(self, obj):
            pass

        async def flush(self):
            if self.fail_flush_times > 0:
                self.fail_flush_times -= 1
                raise IntegrityError("stmt", {}, Exception("dup"))

    # 二次查询仍查不到 → 向上抛
    with pytest.raises(IntegrityError):
        await onto._upsert_concept(FakeDB(), "c", "d", ["a"], "web")

    # 二次查询找到并成功 flush → 返回既有概念
    existing = OntologyConcept(name="c", synonyms=["a"])
    out = await onto._upsert_concept(FakeDB(existing, fail_flush_times=1), "c", "d", ["a"], "web")
    assert out is existing


@pytest.mark.asyncio
async def test_extract_and_align(db, monkeypatch):
    async def fake_resolve(db, owner_id=None):
        return {}

    async def fake_chat(config, messages, temperature=0, profile="flash"):
        return json.dumps({
            "concepts": [
                {"name": "用户", "definition": "d", "synonyms": ["u"], "domain": "web"},
                {"name": " ", "definition": "x"},
            ]
        })

    monkeypatch.setattr(onto, "resolve_first_agent_config", fake_resolve)
    monkeypatch.setattr(onto, "chat_completion_with_config", fake_chat)
    ids = await onto.extract_and_align(db, "用户登录")
    assert len(ids) == 1 and ids[0]
    assert await onto.extract_and_align(db, "   ") == []


@pytest.mark.asyncio
async def test_align_terms(db, monkeypatch):
    assert await onto.align_terms(db, "x") == []

    c = OntologyConcept(name="用户", definition="d", domain="web", synonyms=[])
    db.add(c)
    await db.commit()

    async def fake_resolve(db, owner_id=None):
        return {}

    async def fake_chat(config, messages, temperature=0, profile="flash"):
        return json.dumps({"concept_ids": [c.id, "unknown"]})

    monkeypatch.setattr(onto, "resolve_first_agent_config", fake_resolve)
    monkeypatch.setattr(onto, "chat_completion_with_config", fake_chat)
    out = await onto.align_terms(db, "用户")
    assert out and out[0]["id"] == c.id


@pytest.mark.asyncio
async def test_list_register_graph(db):
    c = await onto.register_concept(db, "概念", "定义", ["a"], "web", parent_id="parent")
    assert c.parent_id == "parent"
    concepts = await onto.list_concepts(db)
    assert concepts
    graph = await onto.get_ontology_graph(db)
    assert graph["concepts"][0]["parent_id"] == "parent"
    assert graph["concepts"][0]["relations"] == {}


# ═══════════════════════════════════════════════════════════════════
# app.core.llm_wiki
# ═══════════════════════════════════════════════════════════════════

from app.core import llm_wiki as wiki


def test_wiki_parse_json():
    assert wiki._parse_json('{"a": 1}') == {"a": 1}
    assert wiki._parse_json('```\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(json.JSONDecodeError):
        wiki._parse_json("nope")


@pytest.mark.asyncio
async def test_organize_articles_lock_unavailable(monkeypatch):
    async def no_lock(*a, **k):
        return None

    monkeypatch.setattr(wiki, "acquire_lock", no_lock)
    assert await wiki.organize_articles(SimpleNamespace(), owner_id="u") == []


@pytest.mark.asyncio
async def test_organize_articles(db, monkeypatch):
    async def fake_lock(*a, **k):
        return "tok"

    released = {}

    async def fake_release(name, tok):
        released["ok"] = (name, tok)

    monkeypatch.setattr(wiki, "acquire_lock", fake_lock)
    monkeypatch.setattr(wiki, "release_lock", fake_release)

    monkeypatch.setattr(wiki.rag, "get_recent_evidence", lambda *a, **k: [])
    assert await wiki.organize_articles(db) == []
    assert released["ok"][1] == "tok"

    evidence = [{"id": "ev_1", "document": "内容1"}]

    async def fake_resolve(db, owner_id=None):
        return {}

    async def fake_chat(config, messages, temperature=0, profile="flash"):
        return json.dumps({"articles": [
            {"title": "T", "summary": "S", "content": "C", "tags": ["a"], "domain": "d"}
        ]})

    monkeypatch.setattr(wiki.rag, "get_recent_evidence", lambda *a, **k: evidence)
    monkeypatch.setattr(wiki, "resolve_first_agent_config", fake_resolve)
    monkeypatch.setattr(wiki, "chat_completion_with_config", fake_chat)
    articles = await wiki.organize_articles(db, owner_id="u1")
    assert len(articles) == 1 and articles[0].owner_id == "u1"


@pytest.mark.asyncio
async def test_organize_locked_pending_empty(db, monkeypatch):
    await db.execute(KnowledgeArticle.__table__.insert().values(
        title="x", evidence_ids=["ev_1"], owner_id="u1", tags=[], concept_ids=[]
    ))
    await db.commit()
    monkeypatch.setattr(wiki.rag, "get_recent_evidence", lambda *a, **k: [
        {"id": "ev_1", "document": "d"}
    ])
    assert await wiki._organize_locked(db, 5, "u1") == []
    assert await wiki._organize_locked(db, 5, None) == []


@pytest.mark.asyncio
async def test_wiki_article_crud(db):
    a = KnowledgeArticle(title="T1", summary="s", content="c", tags=[], evidence_ids=[], concept_ids=[])
    b = KnowledgeArticle(title="T2", summary="s2", content="", tags=[], evidence_ids=[], concept_ids=[], owner_id="u1")
    db.add_all([a, b])
    await db.commit()

    res = await wiki.list_articles(db)
    assert res["total"] == 2
    res2 = await wiki.list_articles(db, owner_id="u1")
    assert res2["total"] == 1

    assert (await wiki.get_article(db, "missing")) is None
    assert (await wiki.get_article(db, b.id, owner_id="other")) is None
    assert (await wiki.get_article(db, b.id, owner_id="u1")).id == b.id

    assert await wiki.delete_article(db, "missing") is False
    assert await wiki.delete_article(db, a.id) is True


def test_query_terms():
    assert wiki._query_terms("") == []
    assert wiki._query_terms("ab") == ["ab"]
    terms = wiki._query_terms("自然语言处理 自然语言")
    assert "自然" in terms and len(terms) <= 8


@pytest.mark.asyncio
async def test_search_articles(db, monkeypatch):
    a = KnowledgeArticle(title="Python 教程", summary="基础语法", content="", tags=[], evidence_ids=[], concept_ids=[])
    b = KnowledgeArticle(title="无关", summary="", content="", tags=[], evidence_ids=[], concept_ids=[], owner_id="u1")
    db.add_all([a, b])
    await db.commit()

    matched = await wiki.search_articles(db, "Python")
    assert matched and matched[0].id == a.id
    fallback = await wiki.search_articles(db, "zzz不存在")
    assert fallback
    owned = await wiki.search_articles(db, "zzz不存在", owner_id="u1")
    assert all(x.owner_id == "u1" for x in owned)


# ═══════════════════════════════════════════════════════════════════
# app.core.jwt_keys
# ═══════════════════════════════════════════════════════════════════

from app.core import jwt_keys as jk


@pytest.fixture(autouse=True)
def _reset_jwt_cache():
    jk.reset_cache()
    yield
    jk.reset_cache()


@pytest.fixture
def jwt_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "jwt_keys_file", str(tmp_path / "keys.json"))
    monkeypatch.setattr(settings, "jwt_key_ring", "")
    monkeypatch.setattr(settings, "jwt_secret_key", "unit-secret")
    monkeypatch.setattr(settings, "jwt_algorithm", "HS256")
    monkeypatch.setattr(settings, "jwt_kms_provider", "")
    monkeypatch.setattr(settings, "jwt_key_rotate_days", 30)
    return tmp_path / "keys.json"


def test_kms_provider_failure(monkeypatch):
    monkeypatch.setattr(jk, "build_provider", lambda: (_ for _ in ()).throw(RuntimeError("no")))
    assert jk._kms_provider() is None


def test_load_raw_ring_provider(monkeypatch):
    class P:
        name = "file"

        def load_ring(self):
            return [{"kid": "k", "secret": "s"}]

    monkeypatch.setattr(jk, "_kms_provider", lambda: P())
    assert jk._load_raw_ring() == [{"kid": "k", "secret": "s"}]

    class PNI(P):
        def load_ring(self):
            raise NotImplementedError

    monkeypatch.setattr(jk, "_kms_provider", lambda: PNI())
    assert jk._load_raw_ring() == []

    class PE(P):
        def load_ring(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(jk, "_kms_provider", lambda: PE())
    assert jk._load_raw_ring() == []


def test_load_raw_ring_sources(monkeypatch, jwt_settings):
    monkeypatch.setattr(jk, "_kms_provider", lambda: None)
    monkeypatch.setattr(settings, "jwt_key_ring", json.dumps([{"kid": "a", "secret": "s"}]))
    assert jk._load_raw_ring() == [{"kid": "a", "secret": "s"}]

    monkeypatch.setattr(settings, "jwt_key_ring", "{bad json")
    assert jk._load_raw_ring() == []

    monkeypatch.setattr(settings, "jwt_key_ring", "")
    jwt_settings.write_text(json.dumps([{"kid": "b", "secret": "s"}]), encoding="utf-8")
    assert jk._load_raw_ring() == [{"kid": "b", "secret": "s"}]

    jwt_settings.write_text("{bad", encoding="utf-8")
    assert jk._load_raw_ring() == []

    jwt_settings.unlink()
    assert jk._load_raw_ring() == []


def test_normalize_variants(jwt_settings):
    keys = jk._normalize([{"kid": "a", "secret": ""}, {"kid": "a", "secret": "s"},
                          {"kid": "a", "secret": "s2"}, {"secret": "s3", "active": True}])
    assert [k["kid"] for k in keys] == ["a", "k4"]
    assert sum(k["active"] for k in keys) == 1

    fallback = jk._normalize([])
    assert fallback[0]["kid"] == jk.DEFAULT_KID and fallback[0]["active"] is True

    multi = jk._normalize([{"kid": "a", "secret": "s", "active": True},
                           {"kid": "b", "secret": "t", "active": True}])
    assert multi[-1]["active"] and not multi[0]["active"]


def test_key_ring_and_signing(jwt_settings, monkeypatch):
    jwt_settings.write_text(json.dumps([{"kid": "k1", "secret": "s1", "active": True}]), encoding="utf-8")
    ring = jk.key_ring()
    assert ring[0]["kid"] == "k1"
    assert jk.key_ring() is ring  # 缓存命中
    assert jk.signing_key() == ("k1", "s1")
    assert jk.verification_keys() == [("k1", "s1")]

    monkeypatch.setattr(jk, "key_ring", lambda: [{"kid": "x", "secret": "y", "active": False}])
    assert jk.signing_key() == ("x", "y")


def test_key_ring_oserror_token(jwt_settings, monkeypatch):
    monkeypatch.setattr(jk.os, "stat", lambda p: (_ for _ in ()).throw(OSError()))
    ring = jk.key_ring()
    assert ring and ring[0]["kid"] == jk.DEFAULT_KID


def test_encode_decode(jwt_settings):
    # 密钥用 32 字节：短密钥会触发 PyJWT 的 InsecureKeyLengthWarning，淹没真实告警
    secret = "s" * 32
    jwt_settings.write_text(
        json.dumps([{"kid": "k1", "secret": secret, "active": True}]), encoding="utf-8"
    )
    token = jk.encode({"sub": "u1"})
    assert jk.decode(token)["sub"] == "u1"
    assert jk.decode(token, verify_exp=False)["sub"] == "u1"

    # 无 kid 的 token 也能走通
    legacy = jwt.encode({"sub": "u2"}, secret, algorithm="HS256")
    assert jk.decode(legacy)["sub"] == "u2"

    # 非 JWT 头：header 解析失败，但密钥环仍尝试
    with pytest.raises(jwt.InvalidTokenError):
        jk.decode("garbage")

    # 未知 kid 的排序分支
    other = jwt.encode(
        {"sub": "u3"}, secret, algorithm="HS256", headers={"kid": "unknown"}
    )
    assert jk.decode(other)["sub"] == "u3"

    expired = jwt.encode(
        {"sub": "u4", "exp": datetime.now(timezone.utc) - timedelta(hours=1)},
        secret, algorithm="HS256", headers={"kid": "k1"},
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        jk.decode(expired)


def test_write_key_ring(jwt_settings, monkeypatch):
    path = jk.write_key_ring([{"kid": "k", "secret": "s", "active": True}])
    assert Path(path).exists()

    monkeypatch.setattr(jk.os, "chmod", lambda *a: (_ for _ in ()).throw(OSError()))
    assert Path(jk.write_key_ring([{"kid": "k2", "secret": "s2", "active": True}])).exists()

    class P:
        name = "file"
        path = "/kms/ring"

        def store_ring(self, entries):
            self.stored = entries

    p = P()
    monkeypatch.setattr(jk, "_kms_provider", lambda: p)
    assert jk.write_key_ring([{"kid": "z", "secret": "s"}]) == "/kms/ring"
    assert p.stored

    class PNoPath(P):
        path = ""

    monkeypatch.setattr(jk, "_kms_provider", lambda: PNoPath())
    assert jk.write_key_ring([]) == "kms:file"


def test_new_key_entry_and_age():
    entry = jk.new_key_entry("p")
    assert entry["kid"].startswith("p") and entry["active"]
    assert jk._age_days({}) >= 10 ** 8
    assert jk._age_days({"created_at": "not-a-date"}) == 0.0
    assert jk._age_days({"created_at": datetime.now(timezone.utc).isoformat()}) < 1
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    assert jk._age_days({"created_at": naive}) < 1


def test_rotate_lock(tmp_path, monkeypatch):
    path = str(tmp_path / "keys")
    assert jk._acquire_rotate_lock(path) is True
    assert (tmp_path / "keys.lock").exists()
    jk._release_rotate_lock(path)
    assert not (tmp_path / "keys.lock").exists()

    # 陈旧锁会被清理
    (tmp_path / "keys.lock").write_text("x", encoding="utf-8")
    os.utime(tmp_path / "keys.lock", (0, 0))
    assert jk._acquire_rotate_lock(path) is True
    jk._release_rotate_lock(path)

    # 新鲜锁 + 时间推进 → 超时
    (tmp_path / "keys.lock").write_text("x", encoding="utf-8")
    times = iter([1000.0, 1000.0, 1000.0, 1000.5])
    monkeypatch.setattr(time, "time", lambda: next(times))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    assert jk._acquire_rotate_lock(path, timeout=0.1) is False

    # 释放不存在的锁不报错
    jk._release_rotate_lock(str(tmp_path / "nope"))


def test_rotate_if_due_variants(jwt_settings, monkeypatch):
    real_acquire = jk._acquire_rotate_lock
    monkeypatch.setattr(jk, "_kms_provider", lambda: None)
    monkeypatch.setattr(settings, "jwt_key_ring", "[]")
    assert jk.rotate_if_due() is None
    monkeypatch.setattr(settings, "jwt_key_ring", "")

    class P:
        name = "env"

    monkeypatch.setattr(jk, "_kms_provider", lambda: P)
    assert jk.rotate_if_due() is None
    monkeypatch.setattr(jk, "_kms_provider", lambda: None)

    # 没有条目
    assert jk.rotate_if_due() is None

    # 未到期
    jwt_settings.write_text(json.dumps([
        {"kid": "k1", "secret": "s1", "active": True,
         "created_at": datetime.now(timezone.utc).isoformat()}
    ]), encoding="utf-8")
    assert jk.rotate_if_due(max_age_days=30) is None

    # 拿不到锁
    jwt_settings.write_text(json.dumps([{"kid": "k1", "secret": "s1"}]), encoding="utf-8")
    monkeypatch.setattr(jk, "_acquire_rotate_lock", lambda p: False)
    assert jk.rotate_if_due(max_age_days=1) is None

    # 成功轮换
    monkeypatch.setattr(jk, "_acquire_rotate_lock", real_acquire)
    jwt_settings.write_text(json.dumps([{"kid": "old", "secret": "s"}]), encoding="utf-8")
    result = jk.rotate_if_due(max_age_days=1, keep_days=100)
    assert result and result["old_kid"] == "old"


def test_rotate_if_due_second_read_empty(jwt_settings, monkeypatch):
    monkeypatch.setattr(jk, "_kms_provider", lambda: None)
    monkeypatch.setattr(settings, "jwt_key_ring", "")
    # 第一次读有到期条目，拿锁后第二次读空 → None
    calls = {"n": 0}

    def fake_load():
        calls["n"] += 1
        if calls["n"] == 1:
            return [{"kid": "old", "secret": "s"}]
        return []

    monkeypatch.setattr(jk, "_load_raw_ring", fake_load)
    monkeypatch.setattr(jk, "_acquire_rotate_lock", lambda p: True)
    monkeypatch.setattr(jk, "_release_rotate_lock", lambda p: None)
    assert jk.rotate_if_due(max_age_days=1) is None


def test_rotate_if_due_second_read_not_due(jwt_settings, monkeypatch):
    monkeypatch.setattr(jk, "_kms_provider", lambda: None)
    monkeypatch.setattr(settings, "jwt_key_ring", "")
    calls = {"n": 0}

    def fake_load():
        calls["n"] += 1
        if calls["n"] == 1:
            return [{"kid": "old", "secret": "s"}]
        return [{"kid": "new", "secret": "t", "active": True,
                 "created_at": datetime.now(timezone.utc).isoformat()}]

    monkeypatch.setattr(jk, "_load_raw_ring", fake_load)
    monkeypatch.setattr(jk, "_acquire_rotate_lock", lambda p: True)
    monkeypatch.setattr(jk, "_release_rotate_lock", lambda p: None)
    monkeypatch.setattr(jk, "write_key_ring", lambda e: "x")
    assert jk.rotate_if_due(max_age_days=1) is None


# ═══════════════════════════════════════════════════════════════════
# app.core.process_limits
# ═══════════════════════════════════════════════════════════════════

from app.core import process_limits as pl


def test_process_limiter_clamps():
    lim = pl.ProcessLimiter(memory_mb=0, cpu_seconds=0, max_processes=0)
    assert lim.memory_bytes >= 64 * 1024 * 1024
    assert lim.cpu_seconds >= 5 and lim.max_processes >= 2


def test_preexec_fn_applies_limits(monkeypatch):
    calls = []

    class FakeResource:
        RLIMIT_CPU = 1
        RLIMIT_AS = 2
        RLIMIT_NPROC = 3

        def setrlimit(self, which, value):
            calls.append((which, value))

    monkeypatch.setitem(sys.modules, "resource", FakeResource())
    pl.ProcessLimiter(memory_mb=128, cpu_seconds=10, max_processes=4).preexec_fn()()
    assert len(calls) == 3


def test_preexec_fn_nproc_failure_and_outer(monkeypatch):
    calls = []

    class NprocFails:
        RLIMIT_CPU = 1
        RLIMIT_AS = 2
        RLIMIT_NPROC = 3

        def setrlimit(self, which, value):
            if which == 3:
                raise ValueError("nope")
            calls.append(which)

    monkeypatch.setitem(sys.modules, "resource", NprocFails())
    pl.ProcessLimiter().preexec_fn()()
    assert 1 in calls and 2 in calls

    class OuterFails:
        RLIMIT_CPU = 1

        def setrlimit(self, which, value):
            raise RuntimeError("boom")

    monkeypatch.setitem(sys.modules, "resource", OuterFails())
    pl.ProcessLimiter().preexec_fn()()  # 异常被吞掉


class _Fn:
    def __init__(self, ret):
        self.ret = ret
        self.calls = []

    def __call__(self, *a):
        self.calls.append(a)
        return self.ret


class _FakeK32:
    def __init__(self, job=1, set_ok=1, assign_ok=1, term_ok=1, close_ok=1):
        self.CreateJobObjectW = _Fn(job)
        self.SetInformationJobObject = _Fn(set_ok)
        self.AssignProcessToJobObject = _Fn(assign_ok)
        self.TerminateJobObject = _Fn(term_ok)
        self.CloseHandle = _Fn(close_ok)


def test_windows_api_and_create_job(monkeypatch):
    k32 = _FakeK32()
    monkeypatch.setattr(pl.ctypes, "WinDLL", lambda *a, **k: k32, raising=False)
    lim = pl.ProcessLimiter()
    assert lim._windows_api() is k32
    assert lim._windows_api() is k32  # 缓存

    monkeypatch.setattr(pl.sys, "platform", "win32")
    assert lim.create_job() is True
    assert lim._job == 1

    bad = pl.ProcessLimiter()
    monkeypatch.setattr(pl.ctypes, "WinDLL", lambda *a, **k: _FakeK32(job=0), raising=False)
    assert bad.create_job() is False

    bad2 = pl.ProcessLimiter()
    monkeypatch.setattr(pl.ctypes, "WinDLL", lambda *a, **k: _FakeK32(set_ok=0), raising=False)
    assert bad2.create_job() is False


def test_create_job_non_windows(monkeypatch):
    monkeypatch.setattr(pl.sys, "platform", "linux")
    assert pl.ProcessLimiter().create_job() is True


def test_attach_variants(monkeypatch):
    lim = pl.ProcessLimiter()
    monkeypatch.setattr(pl.sys, "platform", "linux")
    assert lim.attach(SimpleNamespace()) is True
    lim._job = 1
    assert lim.attach(SimpleNamespace()) is False

    monkeypatch.setattr(pl.sys, "platform", "win32")
    monkeypatch.setattr(lim, "_windows_api", lambda: _FakeK32())
    assert lim.attach(SimpleNamespace(_handle=None)) is False
    assert lim.attach(SimpleNamespace(_handle=5)) is True

    monkeypatch.setattr(lim, "_windows_api", lambda: _FakeK32(assign_ok=0))
    assert lim.attach(SimpleNamespace(_handle=5)) is False

    monkeypatch.setattr(
        lim, "_windows_api", lambda: (_ for _ in ()).throw(RuntimeError("x"))
    )
    assert lim.attach(SimpleNamespace(_handle=5)) is False


def test_terminate_tree_variants(monkeypatch):
    lim = pl.ProcessLimiter()
    monkeypatch.setattr(pl.sys, "platform", "win32")
    lim._job = 1
    lim._windows_api = lambda: _FakeK32()
    lim.terminate_tree(SimpleNamespace(kill=lambda: None))

    monkeypatch.setattr(
        lim, "_windows_api", lambda: (_ for _ in ()).throw(RuntimeError("x"))
    )
    killed = {"v": False}
    lim.terminate_tree(SimpleNamespace(kill=lambda: killed.__setitem__("v", True)))
    assert killed["v"]

    monkeypatch.setattr(pl.sys, "platform", "linux")
    lim._job = None

    def kill_raises():
        raise ProcessLookupError

    lim.terminate_tree(SimpleNamespace(kill=kill_raises))


def test_close_variants(monkeypatch):
    lim = pl.ProcessLimiter()
    lim.close()  # 无 job

    lim._job = 1
    lim._windows_api = lambda: _FakeK32()
    lim.close()
    assert lim._job is None

    lim._job = 1
    lim._windows_api = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    lim.close()
    assert lim._job is None


def test_supported_and_markers(monkeypatch):
    monkeypatch.setattr(pl.sys, "platform", "win32")
    assert pl.supported() is True
    monkeypatch.setattr(pl.sys, "platform", "linux")
    assert pl.supported() is False
    monkeypatch.setattr(pl.os, "setrlimit", lambda *a: None, raising=False)
    assert pl.supported() is True
    assert pl.has_limit_failure(pl.limit_failed_marker("原因"))
    assert not pl.has_limit_failure(None)


# ═══════════════════════════════════════════════════════════════════
# app.core.intent_parser
# ═══════════════════════════════════════════════════════════════════

from app.core import intent_parser as ip


def test_extract_json_variants():
    assert ip._extract_json('{"a": 1}') == {"a": 1}
    assert ip._extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert ip._extract_json('前缀 {"a": 1} 后缀') == {"a": 1}
    assert ip._extract_json('```\n{"a": 1}') == {"a": 1}
    with pytest.raises(ValueError):
        ip._extract_json("没有对象")
    with pytest.raises(ValueError):
        ip._extract_json("{坏}")
    with pytest.raises(ValueError):
        ip._extract_json("[1, 2]")


def test_normalize_subtasks():
    assert ip._normalize_subtasks("x") == []
    out = ip._normalize_subtasks([
        "bad",
        {"node_id": "1", "agent_type": "", "description": 5,
         "files": ["./a.py", "../x", 3],
         "priority": "x", "acceptance": "单条", "dependencies": "bad"},
        {"node_id": "1", "priority": 9, "acceptance": ["  "], "dependencies": ["1", "999"]},
        {"node_id": "3", "priority": 0, "acceptance": [1, "ok"],
         "dependencies": [1]},
    ])
    assert [s["node_id"] for s in out] == ["2", "3", "4"]
    assert out[0]["agent_type"] == "code_agent"
    assert out[0]["files"] == ["a.py"]
    assert out[0]["priority"] == 3
    assert out[0]["acceptance"] == ["单条"]
    assert out[1]["priority"] == 5
    assert out[1]["dependencies"] == ["2"]
    assert out[2]["priority"] == 1


def test_audit_spec_and_apply_repair():
    parsed = {
        "project_spec": {"language": "python"},
        "subtasks": [
            "bad",
            {"node_id": "1", "files": ["a.py"], "acceptance": ["x"], "dependencies": []},
        ],
    }
    spec = ip._audit_spec(parsed)
    assert spec["language"] == "python" and spec["subtasks"][0]["id"] == "1"

    ip._apply_audit_repair(parsed, {
        "language": "go",
        "subtasks": ["bad", {"id": "1", "files": ["b.py"], "acceptance": ["y"], "depends_on": ["0"]}],
    })
    assert parsed["project_spec"]["language"] == "go"
    assert parsed["subtasks"][1]["files"] == ["b.py"]

    parsed2 = {}
    ip._apply_audit_repair(parsed2, {})
    assert parsed2["project_spec"] == {}

    parsed3 = {"project_spec": {}, "subtasks": [{"node_id": "2", "files": ["keep.py"]}]}
    ip._apply_audit_repair(parsed3, {"subtasks": [{"id": "1", "files": ["x.py"]}]})
    assert parsed3["subtasks"][0]["files"] == ["keep.py"]


def test_enforce_project_plan_no_plan():
    parsed = {}
    ip._enforce_project_plan(parsed)
    assert parsed["project_spec"]["audit"]["enforced"] is False


def test_enforce_project_plan_passed(monkeypatch):
    monkeypatch.setattr(ip, "audit_project_plan", lambda spec: {"passed": True, "issues": []})
    parsed = {"project_spec": {"file_tree": ["a.py"]}, "subtasks": []}
    ip._enforce_project_plan(parsed)
    assert parsed["project_spec"]["audit"]["passed"] is True


def test_enforce_project_plan_blocking(monkeypatch):
    monkeypatch.setattr(ip, "audit_project_plan", lambda spec: {
        "passed": False, "issues": [{"code": "duplicate_file_owner"}],
    })
    monkeypatch.setattr(ip, "repair_project_plan", lambda spec, first: {"file_tree": ["a.py"]})
    calls = {"n": 0}

    def fake_audit(spec):
        calls["n"] += 1
        return {"passed": False, "issues": [{"code": "unowned_file", "detail": "x"}]}

    monkeypatch.setattr(ip, "audit_project_plan", fake_audit)
    parsed = {"project_spec": {"file_tree": ["a.py"]}, "subtasks": []}
    with pytest.raises(ValueError):
        ip._enforce_project_plan(parsed)


def test_enforce_project_plan_repaired_ok(monkeypatch):
    seq = iter([
        {"passed": False, "issues": [{"code": "duplicate_file_owner"}]},
        {"passed": True, "issues": []},
    ])
    monkeypatch.setattr(ip, "audit_project_plan", lambda spec: next(seq))
    monkeypatch.setattr(ip, "repair_project_plan", lambda spec, first: {"file_tree": ["a.py"]})
    parsed = {"project_spec": {"file_tree": ["a.py"]}, "subtasks": []}
    ip._enforce_project_plan(parsed)
    assert parsed["project_spec"]["audit"]["repaired"] is True


def test_normalize_semantic_context():
    out = ip._normalize_semantic_context(None, "输入", "code_review")
    assert out["domain"] == "code_quality" and out["confidence"] == 0.7
    out2 = ip._normalize_semantic_context(
        {"domain": 1, "terms": "x", "constraints": "y", "confidence": "high"},
        "输入", "unknown",
    )
    assert out2["domain"] == "software_development"
    assert out2["terms"] == {} and out2["constraints"] == [] and out2["confidence"] == 0.7
    out3 = ip._normalize_semantic_context({"domain": "web", "confidence": 5}, "i", "x")
    assert out3["confidence"] == 1.0


class _CommitDB:
    def __init__(self, fail=False):
        self.fail = fail
        self.committed = 0

    async def commit(self):
        self.committed += 1
        if self.fail:
            raise RuntimeError("commit")


def _patch_parse_deps(monkeypatch, rag_side_effect=None, skills=""):
    async def fake_ctx(*a, **k):
        if rag_side_effect:
            raise rag_side_effect
        return "RAG 上下文"

    async def fake_skills(*a, **k):
        return skills

    async def fake_resolve(*a, **k):
        return {}

    async def fake_chat(*a, **k):
        return json.dumps({
            "intent_type": "not_valid",
            "subtasks": [{"node_id": "1", "description": "d", "agent_type": "code_agent"}],
            "semantic_context": None,
        })

    monkeypatch.setattr(ip, "get_context_for_intent", fake_ctx)
    monkeypatch.setattr(ip, "get_skills_system_prompt", fake_skills)
    monkeypatch.setattr(ip, "resolve_first_agent_config", fake_resolve)
    monkeypatch.setattr(ip, "chat_completion_with_config", fake_chat)
    monkeypatch.setattr(ip, "normalize_project_spec", lambda r: {})
    monkeypatch.setattr(ip, "conflict_files", lambda st: {})
    monkeypatch.setattr(ip, "undecided_files", lambda spec, st: [])
    monkeypatch.setattr(ip, "strip_skill_triggers", lambda t: "")


@pytest.mark.asyncio
async def test_parse_intent_success(monkeypatch):
    _patch_parse_deps(monkeypatch)
    db = _CommitDB()
    out = await ip.parse_intent("@skill 写个登录", db, owner_id="u1")
    assert out["intent_type"] == "code_generation"
    assert out["confidence"] == 0.7
    assert out["semantic_context"]["domain"] == "software_development"


@pytest.mark.asyncio
async def test_parse_intent_rag_and_commit_fail(monkeypatch):
    _patch_parse_deps(monkeypatch, rag_side_effect=RuntimeError("rag down"), skills="技能")
    db = _CommitDB(fail=True)
    out = await ip.parse_intent("写个登录", db)
    assert out["subtasks"]


@pytest.mark.asyncio
async def test_parse_intent_conflicts(monkeypatch):
    _patch_parse_deps(monkeypatch)
    monkeypatch.setattr(ip, "conflict_files", lambda st: {"a.py": ["1", "2"]})
    monkeypatch.setattr(ip, "undecided_files", lambda spec, st: ["b.py"])
    out = await ip.parse_intent("写", _CommitDB())
    assert out["project_spec"]["conflicts"] and out["project_spec"]["undecided"]


# ═══════════════════════════════════════════════════════════════════
# app.core.virus_scan
# ═══════════════════════════════════════════════════════════════════

from app.core import virus_scan as vs


class _FakeSocket:
    def __init__(self, reply):
        self.reply = reply
        self.sent = b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        data, self.reply = self.reply, b""
        return data


def _patch_socket(monkeypatch, reply):
    import socket as socket_mod

    sock = _FakeSocket(reply)
    monkeypatch.setattr(
        socket_mod, "create_connection", lambda *a, **k: sock
    )
    return sock


def test_scan_sync_branches(monkeypatch):
    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    assert vs._scan_sync(b"data") == "skipped"

    monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
    _patch_socket(monkeypatch, b"stream: OK\0")
    assert vs._scan_sync(b"data" * 5000) == "clean"

    _patch_socket(monkeypatch, b"stream: EICAR FOUND\0")
    with pytest.raises(vs.VirusFound):
        vs._scan_sync(b"bad")

    _patch_socket(monkeypatch, b"")
    with pytest.raises(vs.ScannerUnavailable):
        vs._scan_sync(b"x")


@pytest.mark.asyncio
async def test_scan_bytes(monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "")
    assert await vs.scan_bytes("a.bin", b"x") == "skipped"

    monkeypatch.setenv("CLAMAV_HOST", "h")
    _patch_socket(monkeypatch, b"OK\0")
    assert await vs.scan_bytes("a.bin", b"x") == "clean"

    _patch_socket(monkeypatch, b"FOUND\0")
    with pytest.raises(vs.VirusFound):
        await vs.scan_bytes("a.bin", b"x")

    monkeypatch.setattr(vs, "_scan_sync", lambda d: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(vs.ScannerUnavailable):
        await vs.scan_bytes("a.bin", b"x")


def test_scan_file_sync(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    assert vs._scan_file_sync(tmp_path / "a") == "skipped"

    monkeypatch.setenv("CLAMAV_HOST", "h")
    p = tmp_path / "a.bin"
    p.write_bytes(b"abc" * 5000)
    _patch_socket(monkeypatch, b"OK\0")
    assert vs._scan_file_sync(p) == "clean"

    _patch_socket(monkeypatch, b"FOUND\0")
    with pytest.raises(vs.VirusFound):
        vs._scan_file_sync(p)

    _patch_socket(monkeypatch, b"")
    with pytest.raises(vs.ScannerUnavailable):
        vs._scan_file_sync(p)


@pytest.mark.asyncio
async def test_scan_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAMAV_HOST", "h")
    p = tmp_path / "a"
    p.write_text("x", encoding="utf-8")
    _patch_socket(monkeypatch, b"OK\0")
    assert await vs.scan_file("a", p) == "clean"

    monkeypatch.setattr(vs, "_scan_file_sync", lambda path: (_ for _ in ()).throw(vs.VirusFound("v")))
    with pytest.raises(vs.VirusFound):
        await vs.scan_file("a", p)

    monkeypatch.setattr(vs, "_scan_file_sync", lambda path: (_ for _ in ()).throw(RuntimeError("e")))
    with pytest.raises(vs.ScannerUnavailable):
        await vs.scan_file("a", p)


# ═══════════════════════════════════════════════════════════════════
# app.core.code_index
# ═══════════════════════════════════════════════════════════════════

from app.core import code_index as ci


def test_normalize_and_dependency():
    assert ci.normalize_rel_path("a\\b.py") == "a/b.py"
    assert ci.normalize_rel_path("./a/./b.py") == "a/b.py"
    assert ci.normalize_rel_path("/etc/passwd") == ""
    assert ci.normalize_rel_path("C:/x") == ""
    assert ci.normalize_rel_path("a/../b") == ""
    assert ci.normalize_rel_path("") == ""
    assert ci.is_dependency_file("./requirements.txt")
    assert not ci.is_dependency_file("main.py")


def test_signatures_python():
    src = '''
"""模块文档"""
import os
from x import y
MAX = 3
NAME: str = "x"
def f(a: int, *args, b: str = "x", **kwargs) -> str:
    """第一行
    第二行"""
    return "x"
async def g():
    pass
class C(Base, object):
    """类文档"""
    def m(self, v):
        pass
'''
    sig = ci.extract_signatures(src, "python")
    assert "def f" in sig and "class C" in sig and "MAX = ..." in sig
    # 语法错误 → 走正则兜底
    assert "def" in ci.extract_signatures("def x(:\n", "python")


def test_regex_signatures_and_non_python():
    src = """
// comment
# comment
export function foo() {}
interface Bar {}
const x = 1;
"""
    sig = ci.extract_signatures(src, "typescript")
    assert "export function foo" in sig and "interface Bar" in sig
    assert "const x" not in sig


def test_format_args_and_func_line():
    tree = ast.parse(
        "def f(a, /, b: int, *args, c: str, **kw) -> None:\n    '''doc'''\n    pass\n"
    )
    fn = tree.body[0]
    line = ci._func_line(fn, "")
    assert "def f" in line and "-> None" in line and '"""doc"""' in line
    assert "a" in ci._format_args(fn.args)
    assert ci._annotation(None) == ""


def test_python_signatures_syntax_error():
    assert ci._python_signatures("def x(:") is None
    assert "def f(*, a)" in ci._python_signatures("def f(*, a):\n    pass\n")
    ast.parse("x = 1\nY = 2\nZ: int = 3\n")
    assert "Y = ..." in ci._python_signatures("Y = 2\n")
    assert "Z: int" in ci._python_signatures("Z: int = 3\n")


def test_parse_imports():
    assert ci.parse_imports("def x(:", "python") == []
    found = ci.parse_imports(
        "import os\nfrom app.x import y\nfrom . import z\nfrom ..m import n\n", "python"
    )
    assert "os" in found and "app.x" in found and ".z" in found and "..m" in found
    assert ci.parse_imports('import x from "react"; const a = require("lodash");', "js") == [
        "react", "lodash"
    ]
    assert "fmt" in ci.parse_imports('import (\n  "fmt"\n)\n', "go")


def test_module_candidates_and_resolve():
    assert ci.module_to_candidates("", "python") == []
    assert ci.module_to_candidates("app.a", "python") == ["app/a.py", "app/a/__init__.py"]
    assert ci.module_to_candidates("app.a", "ts")[0] == "app/a.ts"
    assert ci.resolve_import("app.a", {"app/a.py"}, "python") == "app/a.py"
    assert ci.resolve_import("app.b", {"app/a.py"}, "python") is None


def test_syntax_error():
    assert ci.syntax_error("a.py", "def x(:") is not None
    assert ci.syntax_error("a.py", "x = 1") is None
    assert ci.syntax_error("a.json", "{bad") is not None
    assert ci.syntax_error("a.json", "{}") is None
    assert ci.syntax_error("a.txt", "whatever") is None


def test_fit_signature():
    assert ci._fit_signature("abc", 0) == ""
    assert ci._fit_signature("short", 100) == "short"
    out = ci._fit_signature("a" * 10 + "\n" + "b" * 10, 12)
    assert "省略" in out
    assert ci._fit_signature("x" * 100, 5) == ""


def test_relevance():
    assert ci._relevance("requirements.txt", [], "code_agent") == 5
    assert ci._relevance("a.py", [], "test_agent") == 4
    assert ci._relevance("src/a.py", ["src/b.py"], "code_agent") == 3
    assert ci._relevance("main.py", [], "code_agent") == 2
    assert ci._relevance("lib/x.py", [], "code_agent") == 1


def test_build_project_context_empty():
    assert ci.build_project_context(
        own_files=[], dep_files={}, existing_files={}, text_outputs=[]
    ) == "无"


def test_build_project_context_rich():
    dep = {
        "app.py": ("x" * 500, "节点1"),
        "requirements.txt": ("fastapi\n", "节点1"),
        "big.py": ("def f():\n" + "    pass\n" * 2000, "节点1"),
    }
    out = ci.build_project_context(
        own_files=["main.py"],
        dep_files=dep,
        existing_files={"old.py": "print(1)"},
        text_outputs=[("计划", "很长的文本" * 500), ("空", ""), ("短", "x")],
        language="python",
        entry_points=["app.py"],
        file_tree=["app.py"],
        existing_paths=["old.py"],
        agent_type="code_agent",
        budget=1500,
    )
    assert "【项目规划】" in out and "【相关源码】" in out
    assert "接口摘要" in out
    assert "已截断" in out


def test_build_project_context_omitted():
    out = ci.build_project_context(
        own_files=[],
        dep_files={"a.py": ("x" * 5000, "o")},
        existing_files={},
        text_outputs=[("t", "y" * 5000)],
        budget=500,
    )
    assert "未注入" in out or "省略" in out


# ═══════════════════════════════════════════════════════════════════
# app.core.rag
# ═══════════════════════════════════════════════════════════════════

from app.core import rag as ragmod


class _Vec:
    def tolist(self):
        return [0.1, 0.2]


class _Model:
    def encode(self, texts, normalize_embeddings=False):
        return _Vec()


class _Coll:
    def __init__(self, total=0, query=None, get=None):
        self._total = total
        self._query = query
        self._get = get
        self.name = ragmod.COLLECTION_NAME
        self.upserted = None

    def count(self):
        return self._total

    def query(self, **kwargs):
        return self._query

    def get(self, **kwargs):
        if self._get is not None:
            return self._get(kwargs)
        return {"ids": [], "documents": [], "metadatas": []}

    def upsert(self, **kwargs):
        self.upserted = kwargs


def test_redact_secrets():
    assert ragmod.redact_secrets("") == ""
    assert "***REDACTED***" in ragmod.redact_secrets("Authorization: Bearer abcdefghijklmnopqrstuvwx")
    out = ragmod.redact_secrets("DB_PASSWORD = 'hunter2'")
    assert "hunter2" not in out and "DB_PASSWORD" in out


def test_build_where():
    assert ragmod._build_where(None, None) is None
    assert ragmod._build_where("code_agent", None) == {"agent_type": "code_agent"}
    assert ragmod._build_where("a", "u") == {"$and": [{"agent_type": "a"}, {"owner_id": "u"}]}


def test_cross_process_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(ragmod, "_LOCK_DIR", str(tmp_path))
    with ragmod._cross_process_lock():
        pass
    assert not (tmp_path / "chroma.lock").exists()

    # finally 里删除失败被吞掉
    real_remove = ragmod.os.remove
    monkeypatch.setattr(
        ragmod.os, "remove", lambda p: (_ for _ in ()).throw(OSError())
    )
    with ragmod._cross_process_lock():
        pass
    monkeypatch.setattr(ragmod.os, "remove", real_remove)

    # 陈旧锁
    lock = tmp_path / "chroma.lock"
    lock.write_text("x", encoding="utf-8")
    os.utime(lock, (0, 0))
    with ragmod._cross_process_lock():
        pass

    # 超时
    lock.write_text("x", encoding="utf-8")
    with pytest.raises(ragmod.ChromaLockTimeout):
        with ragmod._cross_process_lock(timeout=0.06):
            pass


def test_generation(tmp_path, monkeypatch):
    gen = tmp_path / ".generation"
    monkeypatch.setattr(ragmod, "_GENERATION_FILE", str(gen))
    assert ragmod._read_generation() == "0"
    gen.write_text(" 3 ", encoding="utf-8")
    assert ragmod._read_generation() == "3"
    ragmod._bump_generation()
    assert gen.read_text(encoding="utf-8") == "4"
    gen.write_text("abc", encoding="utf-8")
    ragmod._bump_generation()
    assert gen.read_text(encoding="utf-8") == "1"


def test_get_collection(monkeypatch, tmp_path):
    fake_coll = _Coll()
    fake_client = SimpleNamespace(
        get_or_create_collection=lambda **k: fake_coll,
        delete_collection=lambda name: None,
    )
    monkeypatch.setattr(ragmod, "PERSIST_DIR", str(tmp_path))
    monkeypatch.setattr(
        ragmod, "chromadb", SimpleNamespace(PersistentClient=lambda **k: fake_client)
    )
    monkeypatch.setattr(ragmod, "Settings", lambda **k: None)
    monkeypatch.setattr(ragmod, "_GENERATION_FILE", str(tmp_path / ".generation"))
    ragmod._client = None
    ragmod._collection = None
    ragmod._cached_generation = None
    assert ragmod._get_collection() is fake_coll
    assert ragmod._get_collection() is fake_coll
    ragmod._cached_generation = "old"
    assert ragmod._get_collection(verify_generation=False) is fake_coll
    ragmod._client = None
    ragmod._collection = None
    ragmod._cached_generation = None


def test_evidence_doc_id():
    a = ragmod.evidence_doc_id("t", "d", "n")
    assert a == ragmod.evidence_doc_id("t", "d", "n")
    assert a.startswith("ev_")
    assert ragmod.evidence_doc_id("", "d") != ragmod.evidence_doc_id("", "d")


@pytest.mark.asyncio
async def test_index_execution_result(monkeypatch, tmp_path):
    coll = _Coll()
    monkeypatch.setattr(ragmod, "_get_model", lambda: _Model())
    monkeypatch.setattr(ragmod, "_get_collection", lambda: coll)
    monkeypatch.setattr(ragmod, "_cross_process_lock", null_lock)
    doc_id = await ragmod.index_execution_result(
        "code_agent", "desc", {
            "_hidden": "x",
            "files": {"_lang": "py", "a.py": "print(1)", "b.py": 1},
            "long": "z" * 4000,
            "other": 5,
        },
        task_id="t1", owner_id="u1", node_id="n1",
    )
    assert doc_id.startswith("ev_") and coll.upserted
    doc = coll.upserted["documents"][0]
    assert "_hidden" not in doc and "a.py" in doc and "b.py" not in doc


@pytest.mark.asyncio
async def test_search_knowledge(monkeypatch):
    # 关闭混合检索：本用例锁定的是纯向量路径的既有契约，
    # 混合检索（向量+BM25 融合分）的行为由 test_rag_hybrid.py 单测。
    monkeypatch.setattr(ragmod.settings, "rag_hybrid_enabled", False)
    monkeypatch.setattr(ragmod, "_get_model", lambda: _Model())
    monkeypatch.setattr(ragmod, "_cross_process_lock", null_lock)
    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=0))
    assert await ragmod.search_knowledge("q") == []

    results = {
        "ids": [["1", "2"]],
        "documents": [["d1", "d2"]],
        "metadatas": [[{"a": 1}, {"b": 2}]],
        "distances": [[0.0, 1.0]],
    }
    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=2, query=results))
    items = await ragmod.search_knowledge("q", top_k=2)
    assert items[0]["score"] == 1.0 and items[1]["score"] == 0.5

    results_none = {
        "ids": [["1"]], "documents": None, "metadatas": None, "distances": None
    }
    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=1, query=results_none))
    items = await ragmod.search_knowledge("q")
    assert items[0]["document"] == "" and items[0]["score"] == 0.5

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=1, query={"ids": []}))
    assert await ragmod.search_knowledge("q") == []

    assert await ragmod.retrieve_evidence("q") == []


def test_get_recent_evidence(monkeypatch):
    monkeypatch.setattr(ragmod, "_cross_process_lock", null_lock)
    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=0))
    assert ragmod.get_recent_evidence() == []

    def get_none(kwargs):
        return {
            "ids": ["1", "2"],
            "documents": ["a", "b"],
            "metadatas": [{"indexed_at": "1"}, {"indexed_at": "2"}],
        }

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=2, get=get_none))
    items = ragmod.get_recent_evidence(limit=1)
    assert items[0]["id"] == "2"

    seen = {}

    def get_where(kwargs):
        seen.update(kwargs)
        return {"ids": ["x"], "documents": None, "metadatas": None}

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=1, get=get_where))
    items = ragmod.get_recent_evidence(owner_id="u1")
    assert seen["where"] == {"owner_id": "u1"}
    assert items[0]["document"] == "" and items[0]["metadata"] == {}


def test_knowledge_stats(monkeypatch):
    calls = {"n": 0}

    class CountingColl(_Coll):
        def count(self):
            calls["n"] += 1
            return 5

    ragmod._stats_cache.clear()
    monkeypatch.setattr(ragmod, "_get_collection", lambda: CountingColl(total=5))
    stats = ragmod.get_knowledge_stats()
    assert stats["total_documents"] == 5
    ragmod.get_knowledge_stats()
    assert calls["n"] == 1  # 命中缓存

    ragmod._stats_cache.clear()

    def get_ids(kwargs):
        assert kwargs["where"] == {"owner_id": "u1"}
        return {"ids": ["a", "b"]}

    monkeypatch.setattr(ragmod, "_get_collection", lambda: CountingColl(total=5, get=get_ids))
    stats = ragmod.get_knowledge_stats("u1")
    assert stats["total_documents"] == 2
    ragmod._stats_cache.clear()


def test_clear_and_list_documents(monkeypatch, tmp_path):
    deleted = {}

    class FakeClient:
        def delete_collection(self, name):
            deleted["name"] = name

    class ClearColl(_Coll):
        def __init__(self):
            super().__init__(total=3)

    ragmod._client = FakeClient()
    ragmod._collection = ClearColl()
    ragmod._cached_generation = "1"
    monkeypatch.setattr(ragmod, "_cross_process_lock", null_lock)
    monkeypatch.setattr(ragmod, "_get_collection", lambda: ClearColl())
    monkeypatch.setattr(ragmod, "_GENERATION_FILE", str(tmp_path / ".generation"))
    assert ragmod.clear_knowledge_base() == 3
    assert deleted["name"] == ragmod.COLLECTION_NAME
    assert ragmod._collection is None

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=0))
    assert ragmod.list_documents() == {"total": 0, "items": []}

    def get_page(kwargs):
        if "ids" in kwargs and kwargs["ids"] is not None:
            ids = kwargs["ids"]
            return {"ids": ids, "documents": ["d"] * len(ids), "metadatas": [{}] * len(ids)}
        return {"ids": ["1", "2", "3"]}

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=3, get=get_page))
    page = ragmod.list_documents(offset=0, limit=2)
    assert page["total"] == 3 and len(page["items"]) == 2

    page2 = ragmod.list_documents(offset=5, limit=2)
    assert page2 == {"total": 3, "items": []}

    def get_owned(kwargs):
        if "ids" in kwargs and kwargs["ids"] is not None:
            ids = kwargs["ids"]
            return {"ids": ids, "documents": ["d"] * len(ids), "metadatas": [{}] * len(ids)}
        return {"ids": ["a", "b"]}

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=2, get=get_owned))
    owned = ragmod.list_documents(owner_id="u1")
    assert owned["total"] == 2 and len(owned["items"]) == 2

    def get_owned_empty(kwargs):
        return {"ids": []}

    monkeypatch.setattr(ragmod, "_get_collection", lambda: _Coll(total=0, get=get_owned_empty))
    assert ragmod.list_documents(owner_id="u1") == {"total": 0, "items": []}


# ═══════════════════════════════════════════════════════════════════
# app.core.agent_metrics
# ═══════════════════════════════════════════════════════════════════

from app.core import agent_metrics as am


def test_smoothed_rate():
    assert am.smoothed_rate(0, 0, alpha=1, beta=1) == 0.5
    assert am.smoothed_rate(10, 10, alpha=0, beta=0) == 1.0
    assert am.smoothed_rate(1, 0) == settings.agent_metrics_prior_alpha / (
        1 + settings.agent_metrics_prior_alpha + settings.agent_metrics_prior_beta
    )


class _Pipe:
    def __init__(self, store):
        self.store = store

    def incr(self, key):
        self.store[key] = self.store.get(key, 0) + 1

    def expire(self, key, ttl):
        self.store["ttl:" + key] = ttl

    async def execute(self):
        return True


class _MetricRedis:
    def __init__(self, values=None):
        self.store = {}
        self.values = values or {}

    def pipeline(self):
        return _Pipe(self.store)

    async def get(self, key):
        return self.values.get(key)


@pytest.mark.asyncio
async def test_record_attempt(monkeypatch):
    assert (await am.record_attempt("", True)) is None

    fake = _MetricRedis()
    async def fake_get_redis():
        return fake
    monkeypatch.setattr(am, "get_redis", fake_get_redis)
    await am.record_attempt("a1", True)
    assert fake.store["agent:metrics:a1:attempts"] == 1
    assert fake.store["agent:metrics:a1:successes"] == 1

    async def boom():
        raise RuntimeError("redis down")
    monkeypatch.setattr(am, "get_redis", boom)
    assert (await am.record_attempt("a1", False)) is None


@pytest.mark.asyncio
async def test_success_rates(monkeypatch):
    assert (await am.success_rates([])) == {}

    fake = _MetricRedis({"agent:metrics:a:attempts": 4, "agent:metrics:a:successes": 3,
                         "agent:metrics:b:attempts": 0})

    async def fake_get_redis():
        return fake
    monkeypatch.setattr(am, "get_redis", fake_get_redis)
    rates = await am.success_rates(["a", "b"])
    assert "a" in rates and "b" not in rates
    raw = await am.success_rates(["a"], smoothed=False)
    assert raw["a"] == 0.75

    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(am, "get_redis", boom)
    assert (await am.success_rates(["a"])) == {}


# ═══════════════════════════════════════════════════════════════════
# app.core.validator
# ═══════════════════════════════════════════════════════════════════

from app.core import validator as vd


def test_validation_result_helpers():
    r = vd.ValidationResult()
    assert r.passed
    assert r.fail("e").errors == ["e"] and not r.passed
    assert r.warn("w").warnings == ["w"]
    other = vd.ValidationResult().fail("e2").warn("w2")
    r.merge(other)
    assert "e2" in r.errors and "w2" in r.warnings
    assert r.to_dict()["passed"] is False
    assert "ValidationResult" in repr(r)


@pytest.mark.asyncio
async def test_validate_non_dict():
    res = await vd.validate_execution_result("code_agent", "x")
    assert not res.passed and "输出类型错误" in res.errors[0]


@pytest.mark.asyncio
async def test_validate_code_agent_files():
    res = await vd.validate_execution_result("code_agent", {"files": "x", "language": "python"})
    assert any("files 字段类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result("code_agent", {"files": {"_lang": "py"}, "language": "python"})
    assert any("无有效文件" in w for w in res.warnings)
    assert any("所有文件内容" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"files": {"a.py": 1}, "language": "python"}
    )
    assert any("文件内容类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"files": {"a.py": "too short"}, "language": "python"}
    )
    assert any("文件内容较短" in w for w in res.warnings)

    res = await vd.validate_execution_result(
        "code_agent", {"files": {"a.py": "def x(:\n" + "y = 1\n" * 5}, "language": "python"}
    )
    assert any("文件语法错误" in e for e in res.errors)

    ok = await vd.validate_execution_result(
        "code_agent", {"files": {"a.py": "def hello():\n    return 1\n"}, "language": "python"}
    )
    assert ok.passed


@pytest.mark.asyncio
async def test_validate_code_agent_single():
    res = await vd.validate_execution_result("code_agent", {"code": 1, "language": "python"})
    assert any("code 字段类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result("code_agent", {"tests": 1, "language": "python"})
    assert any("tests 字段类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result("code_agent", {"language": "python"})
    assert any("缺少 code" in e for e in res.errors)

    res = await vd.validate_execution_result("code_agent", {"code": "import os\n" + "x = 1\n" * 20})
    assert any("缺失必需字段: language" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"code": "x", "language": 1}
    )
    assert any("language 字段类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"code": "import os\n" + "x = 1\n" * 20, "language": "python", "extra": 1}
    )
    assert any("额外输出字段" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_validate_review_doc_schema():
    res = await vd.validate_execution_result("review_agent", {})
    assert any("缺失必需字段: review" in e for e in res.errors)

    res = await vd.validate_execution_result("review_agent", {"review": 1})
    assert any("字段类型错误" in e for e in res.errors)

    res = await vd.validate_execution_result("review_agent", {"review": "short"})
    assert any("输出较短" in w for w in res.warnings)

    res = await vd.validate_execution_result(
        "review_agent", {"review": "x" * 120, "extra": 1}
    )
    assert any("额外输出字段" in w for w in res.warnings)

    res = await vd.validate_execution_result(
        "doc_agent", {"documentation": "x" * 120}, expected_schema={"documentation": str}
    )
    assert res.passed


@pytest.mark.asyncio
async def test_validate_string_content_branches():
    res = await vd.validate_execution_result(
        "code_agent", {"code": "   ", "language": "python"}
    )
    assert any("空输出" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"code": "def (:", "language": "python"}
    )
    assert any("输出不是有效代码" in e for e in res.errors)

    res = await vd.validate_execution_result(
        "code_agent", {"code": "x = 1", "language": "python"}
    )
    assert any("未检测到关键字" in w for w in res.warnings)

    res = await vd.validate_execution_result(
        "code_agent", {"code": "error: " + "x" * 50, "language": "python"}
    )
    assert any("error" in w for w in res.warnings)

    res = await vd.validate_execution_result(
        "test_agent", {"tests": "just text " * 6, "language": "python"}
    )
    assert any("未检测到关键字" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_validate_simple():
    passed, msg = await vd.validate_execution_result_simple("review_agent", {"review": "x" * 20})
    assert passed and "warnings" in msg
    passed, msg = await vd.validate_execution_result_simple("review_agent", {})
    assert not passed and msg


# ═══════════════════════════════════════════════════════════════════
# app.core.output_parsing
# ═══════════════════════════════════════════════════════════════════

from app.core import output_parsing as op


def test_file_marker_from_text():
    assert op._file_marker_from_text("") == ""
    assert op._file_marker_from_text("### file: a.py") == "a.py"
    assert op._file_marker_from_text("说明\n") == ""


def test_split_by_file_marker():
    raw = "### file: a.py\nprint(1)\n### file: b.py\nprint(2)"
    seg = op._split_by_file_marker(raw)
    assert seg["a.py"] == "print(1)" and seg["b.py"] == "print(2)"


def test_json_output_variants():
    assert op._json_output("### file: a.py\n{}") is None

    fenced = '说明\n```json\n{"files": {"a.py": "x"}}\n```'
    assert op._json_output(fenced)["files"] == {"a.py": "x"}

    assert op._json_output('{"code": "x"}')["code"] == "x"
    assert op._json_output('前缀 {"files": {"b.py": "y"}} 后缀')["files"] == {"b.py": "y"}
    assert op._json_output('```json\n{"a": 1}\n```') is None
    assert op._json_output('{"a": 1}') is None
    assert op._json_output('```json\n[1]\n```') is None
    assert op._json_output('```json\n{bad}\n```') is None


def test_looks_like_json_contract():
    assert op._looks_like_json_contract("```python\nx\n```") is False
    assert op._looks_like_json_contract('```json\n{"files": {}}\n```') is True
    assert op._looks_like_json_contract('{"code": "x"}') is True
    assert op._looks_like_json_contract('{"other": 1}') is False


def test_parse_output_review_doc_plan():
    assert op._parse_output("  review text  ", "review_agent") == {"review": "review text"}
    assert op._parse_output("doc", "doc_agent") == {"documentation": "doc"}
    assert op._parse_output("plan", "plan_agent") == {"plan": "plan"}


def test_parse_output_json():
    out = op._parse_output('{"files": {"a.py": "x"}, "language": "python"}', "code_agent")
    assert out["files"]["a.py"] == "x"
    out = op._parse_output('{"code": "x"}', "code_agent")
    assert out["code"] == "x" and out["language"] == "python"


def test_parse_output_malformed_contract():
    with pytest.raises(op.MalformedAgentOutput):
        op._parse_output('```json\n{"files": {bad}\n```', "code_agent")


def test_parse_output_file_markers_no_fence():
    out = op._parse_output("### file: a.py\nprint(1)\n### file: b.py\nprint(2)", "code_agent")
    assert out["files"]["a.py"] == "print(1)" and out["files"]["b.py"] == "print(2)"
    assert out["files"]["_language"] == "python"


def test_parse_output_fenced_blocks():
    raw = (
        "```python\n"
        "### file: a.py\n"
        "print(1)\n"
        "```\n"
        "```python\n"
        "print(2)\n"
        "```\n"
        "```js\n"
        "console.log(1)\n"
        "```\n"
    )
    out = op._parse_output(raw, "code_agent")
    assert out["files"]["a.py"] == "print(1)"
    assert any(k.startswith("main.") for k in out["files"])
    assert any(k.startswith("code_") for k in out["files"])


def test_parse_output_fenced_marker_variants():
    raw = "### file: a.py\n```python\nprint(1)\n```\n```python\n// file: b.py\nprint(2)\n```\n"
    out = op._parse_output(raw, "code_agent")
    assert out["files"]["b.py"] == "print(2)"

    raw2 = "```python\n// src/c.py\nprint(3)\n```\n"
    out2 = op._parse_output(raw2, "code_agent")
    assert out2["files"]["src/c.py"] == "print(3)"

    raw3 = "```python\n// just a comment\nprint(4)\n```\n"
    out3 = op._parse_output(raw3, "code_agent")
    assert out3["code"] == "// just a comment\nprint(4)"


def test_parse_output_no_blocks():
    assert op._parse_output("code", "code_agent") == {"code": "code", "language": "python"}
    assert op._parse_output("test", "test_agent") == {"tests": "test", "language": "python"}
    assert op._parse_output("x", "other") == {"code": "x", "language": "python"}


# ═══════════════════════════════════════════════════════════════════
# app.core.captcha
# ═══════════════════════════════════════════════════════════════════

from app.core import captcha as cap


def test_prune_local(monkeypatch):
    cap._local.clear()
    cap._local["old"] = ("a", time.time() - 10)
    cap._prune_local()
    assert "old" not in cap._local

    for i in range(cap._LOCAL_MAX_ENTRIES + 5):
        cap._local[str(i)] = ("a", time.time() + i)
    cap._prune_local()
    assert len(cap._local) <= cap._LOCAL_MAX_ENTRIES
    cap._local.clear()


def test_generate_and_render():
    code = cap._generate_code(4)
    assert len(code) == 4 and all(c in cap._ALPHABET for c in code)
    img = cap._render_image(code)
    assert img.startswith("data:image/png;base64,")


class _CapRedis:
    def __init__(self):
        self.data = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)


@pytest.mark.asyncio
async def test_create_captcha_redis(monkeypatch):
    r = _CapRedis()

    async def fake_redis():
        return r
    monkeypatch.setattr(cap, "get_redis", fake_redis)
    out = await cap.create_captcha()
    assert out["captcha_id"] and out["expires_in"] == cap.TTL_SECONDS
    assert out["image"].startswith("data:image/png")


@pytest.mark.asyncio
async def test_create_and_verify_captcha_fallback(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")
    monkeypatch.setattr(cap, "get_redis", boom)
    monkeypatch.setattr(cap, "get_effective_worker_count", lambda: 2)
    cap._local.clear()
    out = await cap.create_captcha()
    assert out["captcha_id"] in cap._local

    assert await cap.verify_captcha("", "") is False
    assert await cap.verify_captcha(out["captcha_id"], "WRONG") is False


@pytest.mark.asyncio
async def test_verify_captcha_redis(monkeypatch):
    r = _CapRedis()

    async def fake_redis():
        return r
    monkeypatch.setattr(cap, "get_redis", fake_redis)
    out = await cap.create_captcha()
    stored = r.data[f"captcha:{out['captcha_id']}"]
    assert await cap.verify_captcha(out["captcha_id"], stored.upper()) is True
    assert await cap.verify_captcha(out["captcha_id"], stored) is False


@pytest.mark.asyncio
async def test_verify_captcha_local_success(monkeypatch):
    async def boom():
        raise RuntimeError("redis down")
    monkeypatch.setattr(cap, "get_redis", boom)
    cap._local["cid"] = ("abcd", time.time() + 100)
    assert await cap.verify_captcha("cid", "ABCD") is True

    cap._local["expired"] = ("abcd", time.time() - 1)
    assert await cap.verify_captcha("expired", "abcd") is False


# ═══════════════════════════════════════════════════════════════════
# app.core.knowledge_base
# ═══════════════════════════════════════════════════════════════════

from app.core import knowledge_base as kb


class _KBDb:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_ingest_evidence(monkeypatch):
    async def fake_index(**kwargs):
        return "ev_x"

    monkeypatch.setattr(kb.rag, "index_execution_result", fake_index)
    assert await kb.ingest_evidence("a", "d", {}) == "ev_x"


@pytest.mark.asyncio
async def test_organize_pending(monkeypatch):
    article = SimpleNamespace(content="c", summary="s", title="t", concept_ids=[])

    async def fake_organize(db, **kwargs):
        return [article]

    async def fake_extract(db, text, runtime_profile="flash"):
        return ["c1"]

    monkeypatch.setattr(kb.llm_wiki, "organize_articles", fake_organize)
    monkeypatch.setattr(kb.ontology, "extract_and_align", fake_extract)
    db = _KBDb()
    out = await kb.organize_pending(db, owner_id="u1")
    assert out[0].concept_ids == ["c1"] and db.commits == 1

    async def empty_organize(db, **kwargs):
        return []

    async def empty_extract(db, text, runtime_profile="flash"):
        return []

    monkeypatch.setattr(kb.llm_wiki, "organize_articles", empty_organize)
    monkeypatch.setattr(kb.ontology, "extract_and_align", empty_extract)
    db2 = _KBDb()
    assert await kb.organize_pending(db2) == []
    assert db2.commits == 0


@pytest.mark.asyncio
async def test_query_all_layers(monkeypatch):
    async def fake_rag(*a, **k):
        return [{"document": "d"}]

    async def fake_wiki(*a, **k):
        return ["a"]

    async def fake_onto(*a, **k):
        return [{"id": "1"}]

    monkeypatch.setattr(kb.rag, "retrieve_evidence", fake_rag)
    monkeypatch.setattr(kb.llm_wiki, "search_articles", fake_wiki)
    monkeypatch.setattr(kb.ontology, "align_terms", fake_onto)
    out = await kb.query("x", _KBDb())
    assert out == {"concepts": [{"id": "1"}], "articles": ["a"], "evidence": [{"document": "d"}]}


@pytest.mark.asyncio
async def test_query_degrades(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(kb.rag, "retrieve_evidence", boom)
    monkeypatch.setattr(kb.llm_wiki, "search_articles", boom)
    monkeypatch.setattr(kb.ontology, "align_terms", boom)
    assert await kb.query("x", _KBDb()) == {"concepts": [], "articles": [], "evidence": []}


@pytest.mark.asyncio
async def test_get_context_for_intent_empty(monkeypatch):
    async def fake_query(*a, **k):
        return {"concepts": [], "articles": [], "evidence": []}

    monkeypatch.setattr(kb, "query", fake_query)
    assert await kb.get_context_for_intent("x", _KBDb()) == ""


@pytest.mark.asyncio
async def test_get_context_for_intent_rich(monkeypatch):
    async def fake_query(*a, **k):
        return {
            "concepts": [{"id": "c1", "name": "概念1"}],
            "articles": [SimpleNamespace(title="T", summary="S", content="C")],
            "evidence": [{"document": "doc", "metadata": {"agent_type": "code", "description": "d"}}],
        }

    import app.pro.extensions as ext

    async def fake_graph(ids, owner_id=None):
        return {"enabled": True, "concepts": [
            {"name": "概念1", "articles": ["a1"], "evidence_count": 2},
        ]}

    monkeypatch.setattr(kb, "query", fake_query)
    monkeypatch.setattr(ext, "graph_context_for_concepts", fake_graph)
    out = await kb.get_context_for_intent("x", _KBDb(), max_chars=4000, owner_id="u1")
    assert "业务概念" in out and "图关联知识" in out
    assert "整理后的知识" in out and "原始依据" in out
    assert len(out) <= 4000


@pytest.mark.asyncio
async def test_get_context_for_intent_graph_degrades(monkeypatch):
    async def fake_query(*a, **k):
        return {"concepts": [{"id": "c1", "name": "n"}], "articles": [], "evidence": []}

    import app.pro.extensions as ext

    async def boom(*a, **k):
        raise RuntimeError("neo4j down")

    monkeypatch.setattr(kb, "query", fake_query)
    monkeypatch.setattr(ext, "graph_context_for_concepts", boom)
    out = await kb.get_context_for_intent("x", _KBDb())
    assert "业务概念" in out


# ═══════════════════════════════════════════════════════════════════
# app.core.skill_loader
# ═══════════════════════════════════════════════════════════════════

from app.core import skill_loader as sl


def test_extract_and_strip_triggers():
    assert sl.extract_trigger_tokens("") == []
    assert sl.extract_trigger_tokens("@a @a #b user@example.com @@@") == ["a", "b"]
    assert sl.strip_skill_triggers("") == ""
    out = sl.strip_skill_triggers("写个  @ui-ux-pro-max  页面\n#ckm:design 样式")
    assert "@" not in out and "页面" in out and "样式" in out


def test_skill_aliases_resolve():
    skill = {"name": "A", "display_name": "Display", "aliases": ["x", ""]}
    assert sl._skill_aliases(skill) == {"a", "display", "x"}
    assert sl.resolve_triggers("", [skill]) == ([], [])
    matched, unknown = sl.resolve_triggers("@x @zzz", [skill])
    assert matched == ["A"] and unknown == ["zzz"]
    # 别名冲突：先到先得
    m2, _ = sl.resolve_triggers("@dup", [{"name": "n1", "aliases": ["dup"]},
                                          {"name": "n2", "aliases": ["dup"]}])
    assert m2 == ["n1"]


def test_resolve_agent_types_and_aliases():
    s = SimpleNamespace(name="brainstorming", config=None)
    assert sl._resolve_agent_types(s) == ["plan_agent", "code_agent"]

    s2 = SimpleNamespace(name="x", config={"agent_types": "code_agent"})
    assert sl._resolve_agent_types(s2) == ["code_agent"]

    s3 = SimpleNamespace(name="x", config={"agent_types": ("a", "b")})
    assert sl._resolve_agent_types(s3) == ["a", "b"]

    s4 = SimpleNamespace(name="x", config={"agent_types": 5})
    assert sl._resolve_agent_types(s4) is None

    s5 = SimpleNamespace(name="x", config={"agent_types": "  "})
    assert sl._resolve_agent_types(s5) is None

    s6 = SimpleNamespace(name="x", config="notdict")
    assert sl._resolve_agent_types(s6) is None

    a1 = SimpleNamespace(name="x", config={"triggers": "t1"})
    assert sl._resolve_aliases(a1) == ["t1"]
    a2 = SimpleNamespace(name="x", config={"aliases": ["t2"]})
    assert sl._resolve_aliases(a2) == ["t2"]
    a3 = SimpleNamespace(name="x", config={"triggers": 5})
    assert sl._resolve_aliases(a3) == []
    a4 = SimpleNamespace(name="x", config="str")
    assert sl._resolve_aliases(a4) == []
    a5 = SimpleNamespace(name="x", config=None)
    assert sl._resolve_aliases(a5) == []


@pytest.mark.asyncio
async def test_load_enabled_skills():
    rows = [
        SimpleNamespace(name="a", content="", display_name="A", config={}),
        SimpleNamespace(name="b", content="body", display_name=None, config={"agent_types": ["plan_agent"]}),
        SimpleNamespace(name="c", content="body", display_name="C", config={}),
    ]

    class FakeDB:
        async def execute(self, stmt):
            return _Result(rows)

    skills = await sl.load_enabled_skills(FakeDB(), agent_type="code_agent")
    assert {s["name"] for s in skills} == {"c"}
    assert skills[0]["display_name"] == "C"

    all_skills = await sl.load_enabled_skills(FakeDB())
    assert {s["name"] for s in all_skills} == {"b", "c"}


def test_truncate_and_index(monkeypatch):
    assert sl._truncate("abc", 0) == "abc"
    assert sl._truncate("abc", 10) == "abc"
    assert "截断" in sl._truncate("abc", 1)
    # 索引契约：每条带一句 description；预算内原样返回，
    # 超预算时从尾部"整条丢弃"并补"其余 N 项"，不把一条说明切成半句。
    short_index = sl._trigger_index([{"name": "a", "description": "短说明"}])
    assert "@a（短说明）" in short_index
    assert "其余" not in short_index
    monkeypatch.setattr(sl, "SKILL_INDEX_MAX_CHARS", 90)
    long_index = sl._trigger_index(
        [{"name": f"n{i}", "description": "说明" * 20} for i in range(10)]
    )
    assert "其余" in long_index and "项见技能库" in long_index


def test_build_skills_prompt_variants(monkeypatch):
    assert sl.build_skills_prompt([]) == ""
    skills = [
        {"name": "a", "content": "A" * 50, "display_name": "A", "aliases": []},
        {"name": "b", "content": "B" * 50, "display_name": "B", "aliases": ["bb"]},
    ]
    # 无触发词、无核心技能、预算足够 → 全量
    full = sl.build_skills_prompt(skills, query="", max_chars=100000)
    assert "### a" in full and "### b" in full

    # 预算很小 → 仍返回标题/按预算裁剪
    small = sl.build_skills_prompt(skills, query="", max_chars=10)
    assert small

    # 显式触发词 + 核心技能
    out = sl.build_skills_prompt(skills, query="@bb", priority=("a",))
    assert "需求显式指定" in out and "角色核心技能" in out
    assert "### b" in out and "### a" in out

    # 未识别触发词
    out2 = sl.build_skills_prompt(skills, query="@zzz")
    assert "未识别" in out2

    # 超出预算 → omitted
    out3 = sl.build_skills_prompt(skills, query="@a @b", max_chars=1, per_skill_max=0)
    assert out3

    # 索引超预算时不追加
    monkeypatch.setattr(sl, "SKILL_INDEX_MAX_CHARS", 5)
    out4 = sl.build_skills_prompt(skills, query="@a @b", max_chars=1)
    assert out4


def test_describe_skills():
    out = sl.describe_skills([{"name": "a", "display_name": "", "aliases": ["x"]}])
    assert out[0]["trigger"] == "@a" and out[0]["aliases"] == ["@x"]


@pytest.mark.asyncio
async def test_get_skills_system_prompt(monkeypatch):
    seen = {}

    async def fake_load(db, agent_type=None, materialize=False):
        # 系统提示词必须要求落盘：技能正文里的 scripts/、references/ 相对路径要以实体目录为根
        seen["materialize"] = materialize
        return [{"name": "karpathy-guidelines", "content": "c", "display_name": "k", "aliases": []}]

    monkeypatch.setattr(sl, "load_enabled_skills", fake_load)
    out = await sl.get_skills_system_prompt(None, agent_type="code_agent")
    assert "karpathy-guidelines" in out
    assert seen["materialize"] is True


# ═══════════════════════════════════════════════════════════════════
# app.core.auth_middleware
# ═══════════════════════════════════════════════════════════════════

from starlette.requests import Request

from app.core import auth_middleware as amw
from app.core.auth_cookies import ACCESS_COOKIE


def _make_request(headers=None, cookies=None, method="GET", path="/"):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        raw.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({
        "type": "http", "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": raw, "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    })


def test_extract_token():
    assert amw._extract_token(_make_request()) == ""
    assert amw._extract_token(_make_request({"Authorization": "Bearer abc"})) == "abc"
    assert amw._extract_token(_make_request(cookies={ACCESS_COOKIE: "cookie-tok"})) == "cookie-tok"
    assert amw._extract_token(
        _make_request({"Authorization": "Bearer head"}, cookies={ACCESS_COOKIE: "c"})
    ) == "head"


class _Session:
    def __init__(self, row=None, raises=False):
        self.row = row
        self.raises = raises

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, *a, **k):
        if self.raises:
            raise RuntimeError("db down")
        return _Result([self.row] if self.row is not None else [])


def _patch_session(monkeypatch, row=None, raises=False):
    import app.db as app_db
    monkeypatch.setattr(app_db, "async_session", lambda: _Session(row, raises))


@pytest.mark.asyncio
async def test_load_active_user(monkeypatch):
    row = SimpleNamespace(id="u1", role="user", status="active", username="u", token_version=2)
    _patch_session(monkeypatch, row)
    out = await amw._load_active_user({"sub": "u1", "tv": 2})
    assert out == {"id": "u1", "role": "user", "username": "u"}

    _patch_session(monkeypatch, raises=True)
    assert await amw._load_active_user({"sub": "u1"}) is None

    _patch_session(monkeypatch, None)
    assert await amw._load_active_user({"sub": "u1"}) is None

    inactive = SimpleNamespace(id="u1", role="user", status="disabled", username="u", token_version=0)
    _patch_session(monkeypatch, inactive)
    assert await amw._load_active_user({"sub": "u1"}) is None

    _patch_session(monkeypatch, row)
    assert await amw._load_active_user({"sub": "u1", "tv": 99}) is None


@pytest.mark.asyncio
async def test_try_session_user(monkeypatch):
    assert await amw._try_session_user(_make_request()) is None

    from app.core import jwt_keys
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "refresh"})
    assert await amw._try_session_user(_make_request({"Authorization": "Bearer x"})) is None

    def boom(t):
        raise jwt.InvalidTokenError("bad")
    monkeypatch.setattr(jwt_keys, "decode", boom)
    assert await amw._try_session_user(_make_request({"Authorization": "Bearer x"})) is None

    row = SimpleNamespace(id="u1", role="user", status="active", username="u", token_version=0)
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    _patch_session(monkeypatch, row)
    assert (await amw._try_session_user(_make_request({"Authorization": "Bearer x"})))["id"] == "u1"


def test_is_agent_self_service():
    assert amw._is_agent_self_service("/api/v1/agents", "POST")
    assert amw._is_agent_self_service("/api/v1/agents/a/heartbeat", "POST")
    assert amw._is_agent_self_service("/api/v1/llm/v1/chat", "POST")
    assert not amw._is_agent_self_service("/api/v1/agents", "GET")
    assert not amw._is_agent_self_service("/api/v1/other", "POST")


@pytest.fixture
def auth_app(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.core.audit as audit_mod
    import app.services.permission_registry as pr

    async def fake_ensure_loaded(session):
        return None

    scheduled = []
    monkeypatch.setattr(pr, "ensure_loaded", fake_ensure_loaded)
    monkeypatch.setattr(audit_mod, "schedule_from_request", lambda req, resp: scheduled.append(req))

    app = FastAPI()
    app.add_middleware(amw.BearerAuthMiddleware)

    @app.get("/api/v1/protected")
    def protected(request: Request):
        return {"user": getattr(request.state, "user", None)}

    @app.post("/api/v1/protected")
    def protected_post(request: Request):
        return {"user": getattr(request.state, "user", None)}

    @app.post("/api/v1/agents")
    def agents(request: Request):
        return {"user": getattr(request.state, "user", None)}

    @app.post("/api/v1/auth/login/")
    def login_with_slash():
        return {"ok": True}

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/docsx")
    def docsx():
        return {"ok": True}

    @app.get("/static")
    def static():
        return {"ok": True}

    return TestClient(app), scheduled


def test_dispatch_public_and_passthrough(auth_app):
    client, _scheduled = auth_app
    assert client.get("/health").status_code == 200
    assert client.get("/docsx").status_code == 200
    assert client.get("/static").status_code == 200
    assert client.options("/api/v1/protected").status_code != 401
    assert client.post("/api/v1/agents").status_code == 200
    # 尾斜杠不应被中间件误判为需认证路径（否则 307 永远走不到）
    assert client.post("/api/v1/auth/login/").status_code == 200


def test_dispatch_no_token(auth_app):
    client, _ = auth_app
    body = client.get("/api/v1/protected").json()
    assert body["detail"].startswith("需要认证")


def test_dispatch_agent_with_access_token(auth_app, monkeypatch):
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    _patch_session(monkeypatch, SimpleNamespace(
        id="u1", role="admin", status="active", username="u", token_version=0
    ))
    resp = client.post("/api/v1/agents", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 200
    assert resp.json()["user"]["id"] == "u1"


def test_dispatch_expired_and_invalid(auth_app, monkeypatch):
    from app.core import jwt_keys
    client, _ = auth_app

    def expired(t):
        raise jwt.ExpiredSignatureError("expired")
    monkeypatch.setattr(jwt_keys, "decode", expired)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401 and resp.json()["code"] == "token_expired"

    def invalid(t):
        raise jwt.InvalidTokenError("bad")
    monkeypatch.setattr(jwt_keys, "decode", invalid)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401


def test_dispatch_wrong_type(auth_app, monkeypatch):
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "refresh", "sub": "u1"})
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401 and resp.json()["code"] == "invalid_token_type"


def test_dispatch_db_error(auth_app, monkeypatch):
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1"})
    _patch_session(monkeypatch, raises=True)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 503


def test_dispatch_user_missing_and_revoked(auth_app, monkeypatch):
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    _patch_session(monkeypatch, None)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401 and resp.json()["code"] == "user_inactive"

    _patch_session(monkeypatch, SimpleNamespace(
        id="u1", role="user", status="active", username="u", token_version=3
    ))
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 401 and resp.json()["code"] == "token_revoked"


def test_dispatch_forbidden_and_success(auth_app, monkeypatch):
    import app.core.permissions as perms
    from app.core import jwt_keys
    client, scheduled = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    _patch_session(monkeypatch, SimpleNamespace(
        id="u1", role="user", status="active", username="u", token_version=0
    ))

    monkeypatch.setattr(perms, "required_permission", lambda path, method: "admin:all")
    monkeypatch.setattr(perms, "has_permission", lambda role, needed: False)
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 403 and resp.json()["code"] == "forbidden"

    monkeypatch.setattr(perms, "has_permission", lambda role, needed: True)
    resp = client.post("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 200
    assert scheduled


def test_dispatch_cookie_token(auth_app, monkeypatch):
    import app.core.permissions as perms
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    monkeypatch.setattr(perms, "required_permission", lambda path, method: None)
    _patch_session(monkeypatch, SimpleNamespace(
        id="u1", role="user", status="active", username="u", token_version=0
    ))
    client.cookies.set(ACCESS_COOKIE, "cookie-tok")
    resp = client.get("/api/v1/protected")
    assert resp.status_code == 200


def test_dispatch_ensure_loaded_failure(auth_app, monkeypatch):
    import app.core.permissions as perms
    import app.services.permission_registry as pr
    from app.core import jwt_keys
    client, _ = auth_app
    monkeypatch.setattr(jwt_keys, "decode", lambda t: {"type": "access", "sub": "u1", "tv": 0})
    monkeypatch.setattr(perms, "required_permission", lambda path, method: None)

    async def boom(session):
        raise RuntimeError("rules down")

    monkeypatch.setattr(pr, "ensure_loaded", boom)
    _patch_session(monkeypatch, SimpleNamespace(
        id="u1", role="user", status="active", username="u", token_version=0
    ))
    resp = client.get("/api/v1/protected", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 200


# ═══════════════════════════════════════════════════════════════════
# app.core.role_sync
# ═══════════════════════════════════════════════════════════════════

from app.core import role_sync as rs


class _RoleDB:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, stmt):
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_load_roles(monkeypatch):
    captured = {}

    def fake_apply(rows):
        captured["rows"] = rows

    monkeypatch.setattr(rs.permissions, "apply_custom_roles", fake_apply)
    row = SimpleNamespace(name="r", label="R", permissions=["p"])
    await rs.load_roles(_RoleDB([row]))
    assert captured["rows"] == [{"name": "r", "label": "R", "permissions": ["p"]}]


@pytest.mark.asyncio
async def test_publish_roles_changed(monkeypatch):
    published = {}

    class R:
        async def publish(self, channel, msg):
            published["c"] = channel

    async def fake_redis():
        return R()
    monkeypatch.setattr(rs, "get_redis", fake_redis)
    await rs.publish_roles_changed()
    assert published["c"] == rs.CHANNEL

    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(rs, "get_redis", boom)
    await rs.publish_roles_changed()


class _PubSub:
    def __init__(self, messages, close_raises=False):
        self.messages = messages
        self.close_raises = close_raises

    async def subscribe(self, channel):
        self.channel = channel

    async def listen(self):
        for m in self.messages:
            yield m

    async def close(self):
        if self.close_raises:
            raise RuntimeError("close")


class _PubSubRedis:
    def __init__(self, pubsub):
        self._pubsub = pubsub

    def pubsub(self):
        return self._pubsub


class _DummySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def _run_loop(monkeypatch, ps, load_raises=False):
    calls = {"n": 0}

    async def get_pubsub():
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError()
        return _PubSubRedis(ps)

    async def fake_session():
        return _DummySession()

    async def fake_load(db):
        if load_raises:
            raise RuntimeError("load")

    monkeypatch.setattr(rs, "get_pubsub_redis", get_pubsub)
    monkeypatch.setattr(rs, "async_session", lambda: _DummySession())
    monkeypatch.setattr(rs, "load_roles", fake_load)
    with pytest.raises(asyncio.CancelledError):
        await rs.role_sync_loop()


@pytest.mark.asyncio
async def test_role_sync_loop(monkeypatch):
    await _run_loop(monkeypatch, _PubSub([{"type": "subscribe"}, {"type": "message"}]))


@pytest.mark.asyncio
async def test_role_sync_loop_load_failure(monkeypatch):
    await _run_loop(
        monkeypatch, _PubSub([{"type": "message"}], close_raises=True), load_raises=True
    )


# ═══════════════════════════════════════════════════════════════════
# app.core.task_orchestrator
# ═══════════════════════════════════════════════════════════════════

from app.core import task_orchestrator as to


def test_build_dag():
    dag = to.build_dag([
        {"node_id": 1, "agent_type": "code_agent", "description": "d",
         "priority": "9", "dependencies": [0], "files": ["a.py", 1],
         "acceptance": ["x", 2]},
        {"node_id": "2", "agent_type": "test_agent", "description": "e",
         "priority": "bad", "dependencies": [], "files": ["b.py"],
         "acceptance": []},
    ], project={"name": "p"})
    assert dag.nodes[0].priority == 5 and dag.nodes[0].files == ["a.py"]
    assert dag.nodes[1].priority == 3
    assert len(dag.edges) == 1
    assert dag.project == {"name": "p"}


def test_validate_dag():
    valid = to.build_dag([
        {"node_id": "1", "agent_type": "a", "description": "d", "dependencies": []},
        {"node_id": "2", "agent_type": "a", "description": "d", "dependencies": ["1"]},
    ])
    assert to.validate_dag(valid)

    unknown = to.build_dag([
        {"node_id": "1", "agent_type": "a", "description": "d", "dependencies": ["9"]},
    ])
    assert not to.validate_dag(unknown)

    cyclic = to.build_dag([
        {"node_id": "1", "agent_type": "a", "description": "d", "dependencies": ["2"]},
        {"node_id": "2", "agent_type": "a", "description": "d", "dependencies": ["1"]},
    ])
    assert not to.validate_dag(cyclic)


def test_topological_levels():
    nodes = to.build_dag([
        {"node_id": "1", "agent_type": "a", "description": "d", "dependencies": []},
        {"node_id": "2", "agent_type": "a", "description": "d", "dependencies": ["1"]},
        {"node_id": "3", "agent_type": "a", "description": "d", "dependencies": ["1"]},
    ]).nodes
    assert to.topological_levels(nodes) == [["1"], ["2", "3"]]

    cyclic = to.build_dag([
        {"node_id": "1", "agent_type": "a", "description": "d", "dependencies": ["2"]},
        {"node_id": "2", "agent_type": "a", "description": "d", "dependencies": ["1"]},
    ]).nodes
    with pytest.raises(ValueError):
        to.topological_levels(cyclic)


# ═══════════════════════════════════════════════════════════════════
# app.core.ip_ban
# ═══════════════════════════════════════════════════════════════════

from app.core import ip_ban as ib


class _BanRedis:
    def __init__(self):
        self.counts = {}
        self.banned = set()
        self.deleted = []

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key, ttl):
        self.expired = (key, ttl)

    async def set(self, key, value, ex=None):
        self.banned.add(key)

    async def delete(self, *keys):
        self.deleted.extend(keys)

    async def exists(self, key):
        return 1 if key in self.banned else 0


@pytest.mark.asyncio
async def test_record_failure(monkeypatch):
    assert await ib.record_failure("") == 0

    r = _BanRedis()

    async def fake_redis():
        return r
    monkeypatch.setattr(ib, "get_redis", fake_redis)
    monkeypatch.setattr(settings, "ip_ban_threshold", 2)
    assert await ib.record_failure("1.1.1.1") == 1
    assert r.expired
    assert await ib.record_failure("1.1.1.1") == 2
    assert ib.BAN_KEY_PREFIX + "1.1.1.1" in r.banned

    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(ib, "get_redis", boom)
    assert await ib.record_failure("2.2.2.2") == 0


@pytest.mark.asyncio
async def test_is_banned_and_clear(monkeypatch):
    r = _BanRedis()

    async def fake_redis():
        return r
    monkeypatch.setattr(ib, "get_redis", fake_redis)
    assert await ib.is_banned("1.1.1.1") is False
    r.banned.add(ib.BAN_KEY_PREFIX + "1.1.1.1")
    assert await ib.is_banned("1.1.1.1") is True
    await ib.clear("1.1.1.1")
    assert ib.FAIL_KEY_PREFIX + "1.1.1.1" in r.deleted

    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(ib, "get_redis", boom)
    assert await ib.is_banned("x") is False
    await ib.clear("x")


# ═══════════════════════════════════════════════════════════════════
# app.core.fallback_registry
# ═══════════════════════════════════════════════════════════════════

from types import ModuleType

from app.core import fallback_registry as fr


@pytest.fixture(autouse=True)
def _clear_fallback_cache():
    fr.reload_templates()
    yield
    fr.reload_templates()


def test_file_templates_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(tmp_path / "none.json"))
    assert fr._file_templates() == {}


def test_file_templates_valid(tmp_path, monkeypatch):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"a": "T1", "b": 1}), encoding="utf-8")
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(p))
    assert fr._file_templates() == {"a": "T1"}


def test_file_templates_invalid(tmp_path, monkeypatch):
    p = tmp_path / "f.json"
    p.write_text("{bad", encoding="utf-8")
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(p))
    assert fr._file_templates() == {}

    p.write_text(json.dumps([1, 2]), encoding="utf-8")
    fr.reload_templates()
    assert fr._file_templates() == {}


def test_get_fallback_template(tmp_path, monkeypatch):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"security_agent": "自定义"}), encoding="utf-8")
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(p))

    fake = ModuleType("app.core.execution_engine")
    fake.AGENT_PROMPTS = {"code_agent": "内置"}
    monkeypatch.setitem(sys.modules, "app.core.execution_engine", fake)

    assert fr.get_fallback_template("security_agent") == "自定义"
    assert fr.get_fallback_template("code_agent") == "内置"
    generic = fr.get_fallback_template("new_agent")
    assert "new_agent" in generic and "{agent_type}" not in generic
    assert fr.get_fallback_template("") == "内置"


def test_get_fallback_template_import_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(tmp_path / "none.json"))
    monkeypatch.setitem(sys.modules, "app.core.execution_engine", ModuleType("app.core.execution_engine"))
    out = fr.get_fallback_template("x")
    assert "x" in out


def test_registered_types(tmp_path, monkeypatch):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"a": "T"}), encoding="utf-8")
    monkeypatch.setattr(fr, "REGISTRY_PATH", str(p))
    fake = ModuleType("app.core.execution_engine")
    fake.AGENT_PROMPTS = {"b": "B"}
    monkeypatch.setitem(sys.modules, "app.core.execution_engine", fake)
    assert fr.registered_types() == ["a", "b"]

    monkeypatch.setitem(sys.modules, "app.core.execution_engine", ModuleType("app.core.execution_engine"))
    assert fr.registered_types() == ["a"]


# ═══════════════════════════════════════════════════════════════════
# app.core.experiment_stats
# ═══════════════════════════════════════════════════════════════════

from app.core import experiment_stats as es


def test_mcnemar_exact():
    assert es.mcnemar_exact(0, 0) == 1.0
    assert es.mcnemar_exact(0, 5) <= 1.0
    assert 0.0 <= es.mcnemar_exact(3, 4) <= 1.0


def test_wilson_interval():
    assert es.wilson_interval(0, 0) == (0.0, 1.0)
    low, high = es.wilson_interval(5, 10)
    assert 0.0 <= low <= high <= 1.0


# ═══════════════════════════════════════════════════════════════════
# app.core.context_builder
# ═══════════════════════════════════════════════════════════════════

from app.core import context_builder as cb


def test_build_context_empty_inputs(monkeypatch):
    captured = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "CTX"

    monkeypatch.setattr(cb, "build_project_context", fake_build)

    st = SimpleNamespace(input_data=None, dependencies=[])
    assert cb._build_context(st, {}) == "CTX"
    assert captured["own_files"] == [] and captured["language"] == "python"

    st2 = SimpleNamespace(input_data="bad", dependencies=None)
    assert cb._build_context(st2, {}, max_chars=100) == "CTX"
    assert captured["budget"] == 100


def test_build_context_full(monkeypatch):
    captured = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "CTX"

    monkeypatch.setattr(cb, "build_project_context", fake_build)
    dep = SimpleNamespace(
        description="上游",
        output_data={
            "_hidden": "x",
            "files": {
                "_lang": "py",
                "a.py": "print(1)",
                "bad": 1,
                "empty.py": "   ",
                "../x.py": "x",
            },
            "plan": "长文本" * 30,
            "short": "x",
        },
    )
    st = SimpleNamespace(
        input_data={
            "files": ["./main.py", 1, "../bad.py"],
            "project": {"language": "python", "file_tree": ["main.py", "main.py"],
                        "entry_points": ["main.py"]},
            "agent_type": "test_agent",
        },
        dependencies=["d1", "missing"],
    )
    assert cb._build_context(st, {"d1": dep}, existing={"a.py": "old"},
                             inventory=["old.py"]) == "CTX"
    assert captured["own_files"] == ["main.py"]
    assert "a.py" in captured["dep_files"]
    assert captured["file_tree"] == ["main.py"]
    assert captured["existing_paths"] == ["old.py"]
    assert captured["agent_type"] == "test_agent"


def test_build_context_dep_without_output(monkeypatch):
    monkeypatch.setattr(cb, "build_project_context", lambda **k: "CTX")
    dep = SimpleNamespace(description=None, output_data=None)
    st = SimpleNamespace(input_data={"files": []}, dependencies=["d1"])
    assert cb._build_context(st, {"d1": dep}) == "CTX"


# ═══════════════════════════════════════════════════════════════════
# app.core.sanitize
# ═══════════════════════════════════════════════════════════════════

from app.core import sanitize as san


def test_is_sensitive_key():
    assert san._is_sensitive_key("api_key")
    assert san._is_sensitive_key("API-KEY")
    assert san._is_sensitive_key("X-API-Key")
    assert san._is_sensitive_key("myToken")
    assert not san._is_sensitive_key("username")


def test_redact_sensitive():
    payload = {
        "_internal": "drop",
        "api_key": "secret-value",
        "nested": {"password": "p", "ok": 1},
        "items": [{"secret": "s"}, 2],
        "tup": ({"token": "t"},),
        "plain": "x",
    }
    out = san.redact_sensitive(payload)
    assert "_internal" not in out
    assert out["api_key"] == "***"
    assert out["nested"]["password"] == "***" and out["nested"]["ok"] == 1
    assert out["items"][0]["secret"] == "***"
    assert out["tup"] == [{"token": "***"}]
    assert out["plain"] == "x"


# ═══════════════════════════════════════════════════════════════════
# 补充边界（收敛剩余 miss 行）
# ═══════════════════════════════════════════════════════════════════

def test_output_parsing_extra():
    # 空白行跳过
    assert op._file_marker_from_text("### file: a.py\n\n") == "a.py"
    # 围栏无换行 → 直接跳过
    assert op._json_output("```json```") is None

    # 无实内容的围栏块：test_agent / 其它类型
    assert "tests" in op._parse_output("```python\n\n```", "test_agent")
    assert "code" in op._parse_output("```python\n\n```", "other")


def test_code_index_dep_shadowed_by_existing():
    out = ci.build_project_context(
        own_files=[],
        dep_files={"a.py": ("上游版本", "节点1")},
        existing_files={"a.py": "磁盘版本"},
        text_outputs=[],
    )
    assert "=== a.py（现有文件" in out
    assert "上游版本" not in out


@pytest.mark.asyncio
async def test_role_sync_loop_outer_exception(monkeypatch):
    calls = {"n": 0}

    async def get_pubsub():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("redis down")
        raise asyncio.CancelledError()

    async def no_sleep(_):
        return None

    monkeypatch.setattr(rs, "get_pubsub_redis", get_pubsub)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        await rs.role_sync_loop()


def test_extract_trigger_empty_token():
    assert sl.extract_trigger_tokens("@.") == []


def test_captcha_font_fallback(monkeypatch):
    from PIL import ImageFont

    real = ImageFont.truetype
    state = {"n": 0}

    def flaky(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError()
        return real(*a, **k)

    monkeypatch.setattr(ImageFont, "truetype", flaky)
    img = cap._render_image("AB12")
    assert img.startswith("data:image/png;base64,")


def test_rotate_lock_getmtime_oserror(tmp_path, monkeypatch):
    path = str(tmp_path / "keys")
    (tmp_path / "keys.lock").write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        jk.os.path, "getmtime", lambda p: (_ for _ in ()).throw(OSError())
    )
    times = iter([1000.0, 1000.0, 1000.0, 1001.0])
    monkeypatch.setattr(time, "time", lambda: next(times))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    assert jk._acquire_rotate_lock(path, timeout=0.1) is False


def test_rag_get_model(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(ragmod, "get_embedding_model", lambda: sentinel)
    assert ragmod._get_model() is sentinel


def test_rag_lock_getmtime_oserror(tmp_path, monkeypatch):
    monkeypatch.setattr(ragmod, "_LOCK_DIR", str(tmp_path))
    lock = tmp_path / "chroma.lock"
    lock.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        ragmod.os.path, "getmtime", lambda p: (_ for _ in ()).throw(OSError())
    )
    times = iter([1000.0, 1000.0, 1000.02])
    monkeypatch.setattr(ragmod.time, "time", lambda: next(times))
    with pytest.raises(ragmod.ChromaLockTimeout):
        with ragmod._cross_process_lock(timeout=0.01):
            pass
    lock.unlink(missing_ok=True)


def test_rag_lock_remove_oserror_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(ragmod, "_LOCK_DIR", str(tmp_path))
    lock = tmp_path / "chroma.lock"
    lock.write_text("x", encoding="utf-8")
    os.utime(lock, (0, 0))
    real_remove = ragmod.os.remove
    state = {"n": 0}

    def flaky_remove(path):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("busy")
        return real_remove(path)

    monkeypatch.setattr(ragmod.os, "remove", flaky_remove)
    with ragmod._cross_process_lock(timeout=0.5):
        pass
    assert state["n"] >= 2
