"""第 18 轮：项目级代码生成能力（文件规划 / 契约上下文 / 落盘合并与校验）。

这一轮针对的是"只能写片段"的根因，所以测试也按三层来写：
规划层（谁写哪个文件）→ 上下文层（下游看到什么）→ 落盘层（拼起来是否自洽）。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.code_index import (
    build_project_context,
    extract_signatures,
    normalize_rel_path,
    parse_imports,
    syntax_error,
)
from app.core.project_manifest import (
    conflict_files,
    file_owners,
    merge_dependency_file,
    merge_package_json,
    merge_requirements,
    normalize_node_files,
    normalize_project_spec,
    undecided_files,
    validate_project_files,
)


# ─── 1. 路径规范化：模型给的路径必须先收敛 ──────────────────────────

def test_normalize_rel_path():
    assert normalize_rel_path("./src/main.py") == "src/main.py"
    assert normalize_rel_path("src\\app\\main.py") == "src/app/main.py"
    assert normalize_rel_path("/abs/path.py") == ""      # 绝对路径拒绝
    assert normalize_rel_path("C:/win/path.py") == ""    # 盘符拒绝
    assert normalize_rel_path("../escape.py") == ""      # 穿越拒绝
    assert normalize_rel_path("a/../../b.py") == ""
    assert normalize_rel_path("") == ""


def test_normalize_node_files_dedupes_and_drops_invalid():
    files = normalize_node_files(["a.py", "./a.py", "../x.py", 123, "/etc/passwd"])
    assert files == ["a.py"]


# ─── 2. 项目清单：文件归属与冲突 ────────────────────────────────────

def test_project_spec_derived_when_model_omits_it():
    parsed = {
        "constraints": {"language": "Python", "framework": "FastAPI"},
        "subtasks": [
            {"node_id": "1", "files": ["app/models/user.py", "requirements.txt"]},
            {"node_id": "2", "files": ["app/main.py"]},
        ],
    }
    spec = normalize_project_spec(parsed)
    assert spec["language"] == "python"
    assert spec["framework"] == "FastAPI"
    # 模型没给 file_tree，从子任务反推，不能是空清单
    assert set(spec["file_tree"]) == {"app/models/user.py", "requirements.txt", "app/main.py"}


def test_entry_points_are_merged_into_file_tree():
    parsed = {
        "project_spec": {
            "language": "python",
            "file_tree": ["app/main.py"],
            "entry_points": ["app/main.py", "run.py"],
        },
        "subtasks": [],
    }
    spec = normalize_project_spec(parsed)
    assert "run.py" in spec["file_tree"]  # 入口必须真的存在于清单里
    assert spec["entry_points"] == ["app/main.py", "run.py"]


def test_file_owners_and_conflicts():
    subtasks = [
        {"node_id": "1", "files": ["a.py", "req.txt"]},
        {"node_id": "2", "files": ["a.py"]},
        {"node_id": "3", "files": ["b.py"]},
    ]
    owners = file_owners(subtasks)
    assert owners["a.py"] == ["1", "2"]
    assert conflict_files(subtasks) == {"a.py": ["1", "2"]}


def test_undecided_files():
    spec = {"file_tree": ["a.py", "b.py", "c.py"]}
    subtasks = [{"node_id": "1", "files": ["a.py"]}]
    assert undecided_files(spec, subtasks) == ["b.py", "c.py"]


# ─── 3. 依赖清单合并：不能互相覆盖 ──────────────────────────────────

def test_merge_requirements_keeps_both_sides():
    old = "fastapi==1.0\nuvicorn\n# comment\n"
    new = "fastapi==2.0\npytest\nPyJWT\n"
    merged = merge_requirements(old, new)
    lines = [l for l in merged.splitlines() if l and not l.startswith("#")]
    # 同名包只留一次（新版本胜出），但两边的独有依赖都在
    assert sum(1 for l in lines if l.lower().startswith("fastapi")) == 1
    assert "uvicorn" in merged and "pytest" in merged and "PyJWT" in merged


def test_merge_requirements_treats_pyjwt_and_pyjwt_dash_case_as_same():
    merged = merge_requirements("pyjwt\n", "PyJWT\n")
    assert len([l for l in merged.splitlines() if l.strip()]) == 1


def test_merge_package_json_deep_merges_dependencies():
    old = json.dumps({"name": "app", "dependencies": {"react": "^18"}})
    new = json.dumps({"name": "app", "dependencies": {"axios": "^1"}, "scripts": {"dev": "vite"}})
    data = json.loads(merge_dependency_file("package.json", old, new))
    assert set(data["dependencies"]) == {"react", "axios"}
    assert data["scripts"]["dev"] == "vite"


def test_merge_dependency_file_passthrough_for_source():
    assert merge_dependency_file("src/main.py", "old", "new") == "new"


# ─── 4. 契约摘要：整篇放不下时给签名，而不是半截代码 ────────────────

SAMPLE = '''import os

MAX_RETRY = 3


class UserRepo:
    """用户仓库"""

    def __init__(self, db):
        self.db = db

    async def find(self, uid: str) -> dict:
        rows = await self.db.query(uid)
        return rows[0]


def build_repo(dsn: str = "") -> UserRepo:
    return UserRepo(dsn)
'''


def test_extract_signatures_has_contract_without_body():
    sig = extract_signatures(SAMPLE, "python")
    assert "class UserRepo:" in sig
    assert "find" in sig and "build_repo" in sig
    assert "MAX_RETRY" in sig
    # 函数体不该出现在摘要里（否则摘要也就成了"半截代码"）
    assert "rows = await self.db.query" not in sig


def test_extract_signatures_falls_back_for_broken_source():
    sig = extract_signatures("def broken(:\n  pass\ndef ok():\n  pass", "python")
    assert "def ok()" in sig  # AST 失败后走正则兜底，不能直接返回空


def test_parse_imports_python():
    src = "import os\nfrom app.models import User\nfrom . import helpers\n"
    mods = parse_imports(src, "python")
    assert "os" in mods and "app.models" in mods


def test_syntax_error_detects_broken_python_and_json():
    assert syntax_error("a.py", "print(1)") is None
    assert syntax_error("a.py", "def f(:") is not None
    assert syntax_error("package.json", '{"a": 1}') is None
    assert syntax_error("package.json", '{"a": }') is not None
    # 其它语言不猜，避免误报
    assert syntax_error("main.go", "func broken(") is None


# ─── 5. 项目级校验：内部 import 必须落到真实文件 ────────────────────

def test_validate_project_files_catches_missing_internal_module():
    files = {
        "app/main.py": "from app.api.users import router\n",
        "app/api/users.py": "from app.models.user import User\n",
    }
    report = validate_project_files(files, "python", entry_points=["app/main.py"])
    assert not report["ok"]
    # app 是生成文件里真实存在的包，但 app.models.user 没有对应文件
    assert any("app.models.user" in e for e in report["errors"])


def test_validate_project_files_ignores_third_party():
    files = {"app/main.py": "import fastapi\nfrom app.core import x\n", "app/core.py": "y = 1\n"}
    report = validate_project_files(files, "python")
    assert report["ok"], report["errors"]


def test_validate_project_files_reports_missing_entry_point():
    report = validate_project_files({"a.py": "x = 1\n"}, "python", entry_points=["main.py"])
    assert any("入口文件未生成" in w for w in report["warnings"])


# ─── 6. 上下文渲染：谁写哪个文件 + 关键文件给全文 ───────────────────

def test_context_declares_own_files_and_full_small_content():
    ctx = build_project_context(
        own_files=["app/api/users.py"],
        dep_files={"app/models/user.py": ("class User:\n    id: str\n", "节点1")},
        existing_files={},
        text_outputs=[],
        language="python",
        file_tree=["app/models/user.py", "app/api/users.py"],
        budget=8000,
    )
    assert "本节点必须输出以下文件：app/api/users.py" in ctx
    assert "class User:" in ctx          # 小文件给全文
    assert "不要重复定义" in ctx


def test_context_uses_signature_when_file_too_large():
    big = "class User:\n    pass\n\n" + "\n".join(f"def f{i}():\n    return {i}" for i in range(400))
    ctx = build_project_context(
        own_files=["app/api/users.py"],
        dep_files={"app/models/user.py": (big, "节点1")},
        existing_files={},
        text_outputs=[],
        language="python",
        budget=1200,
    )
    assert "接口摘要" in ctx
    assert "class User:" in ctx
    # 关键：没有把函数截断成半个函数体
    assert "return 399" not in ctx


def test_context_prioritizes_dependency_manifest():
    ctx = build_project_context(
        own_files=["app/api/users.py"],
        dep_files={
            "app/other.py": ("x = 1\n" * 200, "节点9"),
            "requirements.txt": ("fastapi\nuvicorn\n", "节点1"),
        },
        existing_files={},
        text_outputs=[],
        language="python",
        budget=900,
    )
    assert "requirements.txt" in ctx and "fastapi" in ctx


def test_context_lists_existing_project_files():
    """在已有项目上加功能时，必须让模型知道已有哪些文件。"""
    ctx = build_project_context(
        own_files=["app/api/orders.py"],
        dep_files={},
        existing_files={},
        text_outputs=[],
        language="python",
        existing_paths=["app/models/user.py", "app/core/db.py"],
        budget=4000,
    )
    assert "已存在的文件" in ctx
    assert "app/models/user.py" in ctx
    assert "不要重复实现" in ctx


def test_context_marks_omitted_when_over_budget():
    deps = {f"f{i}.py": ("z" * 900, "节点") for i in range(20)}
    ctx = build_project_context(
        own_files=[],
        dep_files=deps,
        existing_files={},
        text_outputs=[],
        language="python",
        budget=1000,
    )
    assert "未注入" in ctx or "接口摘要" in ctx


# ─── 7. _build_context 端到端（含已有文件注入）──────────────────────

def _subtask(node_id: str, *, files=None, deps=None, output=None, agent_type="code_agent"):
    from app.models.task import SubTask

    return SubTask(
        id=str(uuid.uuid4()),
        task_id="t-1",
        node_id=node_id,
        description=f"节点 {node_id}",
        dependencies=deps or [],
        input_data={"files": files or [], "agent_type": agent_type,
                    "project": {"language": "python", "file_tree": files or []}},
        output_data=output,
    )


def test_build_context_injects_existing_file_version():
    from app.core.execution_engine import _build_context

    target = _subtask("2", files=["app/main.py"], deps=[])
    existing = {"app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"}
    ctx = _build_context(target, {}, existing=existing)
    assert "现有文件，在其基础上修改" in ctx
    assert "app = FastAPI()" in ctx


def test_build_context_no_deps_still_declares_plan():
    from app.core.execution_engine import _build_context

    target = _subtask("1", files=["app/main.py"])
    ctx = _build_context(target, {})
    assert "本节点必须输出以下文件" in ctx


# ─── 8. 落盘：合并依赖、标记语法错误、记录冲突 ──────────────────────

@pytest.mark.asyncio
async def test_save_code_to_project_is_project_level(tmp_path, monkeypatch):
    from app.api.deps import async_session
    from app.core import execution_engine as ee
    from app.models.base import Base
    from app.models.intent import Intent
    from app.models.project import Project
    from app.models.task import SubTask, Task

    db_path = tmp_path / "save.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(ee, "PROJECTS_DIR", tmp_path / "projects")
    # 预置磁盘上已存在的依赖清单，验证合并而不是覆盖
    project_dir = tmp_path / "projects" / "p-1"
    project_dir.mkdir(parents=True)
    (project_dir / "requirements.txt").write_text("fastapi\n", encoding="utf-8")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with Session() as s:
        s.add(Project(id="p-1", name="demo", files=[], file_count=0, total_size=0))
        s.add(Intent(id="i-1", user_input="做个用户服务", project_id="p-1",
                     status="parsed", parsed={}, created_at=now, updated_at=now))
        s.add(Task(id="t-1", intent_id="i-1", status="running",
                   dag_definition={"project": {"language": "python", "entry_points": ["app/main.py"]}},
                   created_at=now, updated_at=now))
        s.add(SubTask(id="s-1", task_id="t-1", node_id="1", description="模型层",
                      status="completed", input_data={},
                      output_data={"files": {"app/models/user.py": "class User:\n    pass\n",
                                             "requirements.txt": "uvicorn\n"},
                                   "language": "python"}))
        s.add(SubTask(id="s-2", task_id="t-1", node_id="2", description="入口",
                      status="completed", input_data={},
                      output_data={"files": {"app/main.py": "from app.models.user import User\n"
                                                          "\napp = User()\n",
                                             "app/broken.py": "def f(:\n"},
                                   "language": "python"}))
        await s.commit()

        task = await s.get(Task, "t-1")
        await ee._save_code_to_project(s, task)

    # 1) 文件都落盘了
    assert (project_dir / "app/models/user.py").is_file()
    assert (project_dir / "app/main.py").is_file()
    # 2) 依赖清单是合并结果，不是后者覆盖前者
    reqs = (project_dir / "requirements.txt").read_text(encoding="utf-8")
    assert "fastapi" in reqs and "uvicorn" in reqs
    # 3) 语法坏文件标记出来，但不阻断其它文件
    async with Session() as s:
        project = await s.get(Project, "p-1")
        by_path = {f["path"]: f for f in project.files}
    assert by_path["app/broken.py"]["valid"] is False
    assert "syntax_error" in by_path["app/broken.py"]
    assert by_path["app/main.py"]["valid"] is True
    assert by_path["app/models/user.py"]["owners"] == ["1(模型层)"]
    # 4) 临时文件不残留（原子写入）
    assert not list(project_dir.rglob("*.tmp"))

    await engine.dispose()
