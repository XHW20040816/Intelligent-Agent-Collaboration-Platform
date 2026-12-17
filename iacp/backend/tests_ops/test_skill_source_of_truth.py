"""技能的唯一真源边界：表在运行，快照只用于建库，代码只兜底。

2026-12-15 的疑问是"技能不是应该在表里、前端从表里控吗，怎么跑到后端目录里了"。
现在 `backend/skills/` 已删除，边界由四件事保证，本文件逐条钉住：
- 快照 → 表：`seed_skills.py` 从 `seeds/skills-seed.json` 导入，只补不覆盖；
- 表 → 提示词：`config.core_for` 优先于 `CORE_SKILLS` 常量，未配置才回退；
- 表 → 执行期文件：`config.files` 由 `materialize_skill_files` 落盘，路径穿越被拒；
- 表 → 实验：`build_skill_block(source="db")` 读同一张表，并记录来源与正文指纹。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "scripts"))

import seed_skills  # noqa: E402

from app.core import skill_loader  # noqa: E402
from app.core.skill_loader import CORE_SKILLS, core_skill_names  # noqa: E402
from app.models.skill import SkillConfig  # noqa: E402


def _skill(name: str, content: str = "body", config: dict | None = None) -> SkillConfig:
    return SkillConfig(name=name, content=content, config=config or {}, enabled=True)


def _seed_file(tmp_path: Path, skills: list[dict]) -> Path:
    path = tmp_path / "skills-seed.json"
    path.write_text(json.dumps({"version": 1, "skills": skills}, ensure_ascii=False), encoding="utf-8")
    return path


# ─── 快照 → 表：只补不覆盖 ────────────────────────────────────────────


def test_merge_config_fills_defaults_without_overriding_table():
    parsed = {"config": {"agent_types": ["plan_agent"], "core_for": ["plan_agent"]}}
    # 表里运营已经改过的值必须原样保留，否则 seed 一跑就把前端配置抹了
    existing = {"agent_types": ["code_agent"], "core_for": [], "triggers": ["写方案"]}
    merged = seed_skills.merge_config(existing, parsed)
    assert merged["agent_types"] == ["code_agent"]
    assert merged["core_for"] == []
    assert merged["triggers"] == ["写方案"]
    # 表里缺的键才用快照默认值补
    assert seed_skills.merge_config({}, parsed) == parsed["config"]


def test_merge_config_backfills_files_but_never_overwrites(tmp_path):
    payload = {"files": {"scripts/a.py": "print(1)"}}
    parsed = {"config": {"agent_types": [], "core_for": [], "files": payload["files"]}}
    # 表里没有 files → 补上（老库升级路径）
    assert seed_skills.merge_config({"agent_types": []}, parsed)["files"] == payload["files"]
    # 表里已有 files → 保留表的版本，seed 不覆盖用户改过的脚本
    existing = {"agent_types": [], "files": {"scripts/a.py": "print(2)"}}
    assert seed_skills.merge_config(existing, parsed)["files"] == {"scripts/a.py": "print(2)"}


def test_load_seed_falls_back_to_builtin_role_map(tmp_path):
    path = _seed_file(
        tmp_path,
        [
            {"name": "plan-writing", "display_name": "方案写作", "content": "正文"},
            {"name": "custom", "content": "自定义", "config": {"agent_types": ["doc_agent"]}},
        ],
    )
    items = seed_skills.load_seed(path)
    by_name = {item["name"]: item for item in items}
    # 快照没写角色时用内置默认映射，避免第一次进表就是空配置
    assert by_name["plan-writing"]["config"]["agent_types"] == ["plan_agent"]
    assert by_name["plan-writing"]["config"]["core_for"] == ["plan_agent"]
    # 快照写了的角色原样保留
    assert by_name["custom"]["config"]["agent_types"] == ["doc_agent"]


def test_load_seed_rejects_missing_or_empty_snapshot(tmp_path):
    for path, needle in (
        (tmp_path / "absent.json", "不存在"),
        (_seed_file(tmp_path, []), "为空"),
    ):
        try:
            seed_skills.load_seed(path)
        except SystemExit as exc:
            assert needle in str(exc)
        else:  # pragma: no cover - 明确失败路径
            raise AssertionError("缺快照必须报错，不能静默导入 0 个技能")


def test_diff_snapshots_reports_every_kind_of_drift():
    files = [
        {"name": "a", "content": "x", "config": {"agent_types": ["plan_agent"], "core_for": []}},
        {"name": "b", "content": "y", "config": {"agent_types": [], "core_for": ["code_agent"]}},
    ]
    rows = [
        {
            "name": "a",
            "content": "x-changed",
            "config": {"agent_types": ["plan_agent"], "core_for": []},
        },
        {
            "name": "b",
            "content": "y",
            "config": {"agent_types": ["review_agent"], "core_for": ["code_agent"]},
        },
        {"name": "orphan", "content": "z", "config": {}},
    ]
    report = seed_skills.diff_snapshots(files, rows)
    assert report["content_drift"] == ["a"]
    assert [item["name"] for item in report["config_drift"]] == ["b"]
    assert report["extra_in_db"] == ["orphan"]
    assert report["missing_in_db"] == []
    assert report["clean"] is False


def test_diff_snapshots_detects_file_payload_drift():
    """附属文件也算真源：表里被改过的脚本必须让 --check 变红。"""
    seed_files = {"scripts/build.py": "print(1)"}
    files = [
        {
            "name": "chinese-thesis-workbench",
            "content": "正文",
            "config": {"agent_types": [], "core_for": [], "files": seed_files},
        }
    ]
    rows = [
        {
            "name": "chinese-thesis-workbench",
            "content": "正文",
            "config": {"agent_types": [], "core_for": [], "files": {"scripts/build.py": "print(2)"}},
        }
    ]
    report = seed_skills.diff_snapshots(files, rows)
    assert [item["name"] for item in report["files_drift"]] == ["chinese-thesis-workbench"]
    assert report["clean"] is False


def test_diff_snapshots_treats_db_only_rows_as_info_not_drift():
    """表里多出来的技能（用户在前端自建）不该让 --check 永远红。"""
    files = [{"name": "a", "content": "x", "config": {"agent_types": [], "core_for": []}}]
    rows = [
        {"name": "a", "content": "x", "config": {"agent_types": [], "core_for": []}},
        {"name": "demo-skill", "content": "z", "config": {}},
    ]
    report = seed_skills.diff_snapshots(files, rows)
    assert report["extra_in_db"] == ["demo-skill"]
    assert report["clean"] is True


def test_diff_snapshots_is_clean_when_identical():
    files = [{"name": "a", "content": "x", "config": {"agent_types": ["plan_agent"], "core_for": []}}]
    rows = [
        {
            "name": "a",
            "content": "x",
            "config": {"agent_types": ["plan_agent"], "core_for": []},
        }
    ]
    report = seed_skills.diff_snapshots(files, rows)
    assert report["clean"] is True


# ─── 表 → 提示词：core_for 优先，常量兜底 ─────────────────────────────


def test_core_skill_names_prefers_table_over_constant():
    # 表里把 code_agent 的核心技能改成 writing-plans（常量里是 karpathy-guidelines），
    # 证明生效的是表不是常量
    skills = [{"name": "writing-plans", "core_for": ["code_agent"]}]
    assert core_skill_names(skills, "code_agent") == ["writing-plans"]
    assert core_skill_names([], "code_agent") == CORE_SKILLS["code_agent"]


def test_resolve_core_roles_tolerates_bad_shapes():
    assert skill_loader._resolve_core_roles(_skill("x", config={})) is None
    assert skill_loader._resolve_core_roles(_skill("x", config={"core_for": "plan_agent"})) == ["plan_agent"]
    assert skill_loader._resolve_core_roles(_skill("x", config={"core_for": 3})) == []
    assert skill_loader._resolve_core_roles(_skill("x", config={"core_for": ["", " plan_agent "]})) == ["plan_agent"]


def test_load_enabled_skills_exposes_core_for(monkeypatch):
    """加载结果要带 core_for，否则上游无法按表决定核心技能。"""
    import asyncio

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return [_skill("plan-writing", config={"core_for": ["plan_agent"]})]

    class _DB:
        async def execute(self, _stmt):
            return _Result()

    skills = asyncio.run(skill_loader.load_enabled_skills(_DB()))
    assert skills[0]["core_for"] == ["plan_agent"]
    # 默认不落盘：列表页读技能不该触碰文件系统
    assert "root" not in skills[0]


# ─── 表 → 执行期文件：落盘、幂等、防穿越 ──────────────────────────────


def test_materialize_skill_files_writes_text_and_base64(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_loader, "SKILL_RUNTIME_DIR", tmp_path / "runtime")
    root = skill_loader.materialize_skill_files(
        "demo",
        {"scripts/run.py": "print('hi')", "assets/logo.png": "b64:" + "aGVsbG8="},
    )
    assert (root / "scripts" / "run.py").read_text(encoding="utf-8") == "print('hi')"
    assert (root / "assets" / "logo.png").read_bytes() == b"hello"


def test_materialize_skill_files_is_idempotent_and_blocks_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_loader, "SKILL_RUNTIME_DIR", tmp_path / "runtime")
    root = skill_loader.materialize_skill_files("demo", {"a.txt": "v1"})
    target = root / "a.txt"
    first_mtime = target.stat().st_mtime_ns
    # 内容没变不该重写（避免每次加载都产生磁盘写）
    skill_loader.materialize_skill_files("demo", {"a.txt": "v1"})
    assert target.stat().st_mtime_ns == first_mtime
    # 内容变了要覆盖
    skill_loader.materialize_skill_files("demo", {"a.txt": "v2"})
    assert target.read_text(encoding="utf-8") == "v2"
    # `..` 一律拒绝，不能写到技能目录之外
    skill_loader.materialize_skill_files("demo", {"../../evil.txt": "x"})
    assert not (tmp_path / "evil.txt").exists()


def test_load_enabled_skills_materializes_only_when_asked(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(skill_loader, "SKILL_RUNTIME_DIR", tmp_path / "runtime")

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return [
                _skill(
                    "with-files",
                    config={"files": {"scripts/a.py": "print(1)"}},
                )
            ]

    class _DB:
        async def execute(self, _stmt):
            return _Result()

    plain = asyncio.run(skill_loader.load_enabled_skills(_DB()))
    assert "root" not in plain[0]
    assert not (tmp_path / "runtime").exists()

    materialized = asyncio.run(skill_loader.load_enabled_skills(_DB(), materialize=True))
    assert Path(materialized[0]["root"]) == tmp_path / "runtime" / "with-files"
    assert (tmp_path / "runtime" / "with-files" / "scripts" / "a.py").is_file()


def test_skill_block_declares_resource_root():
    """带附属文件的技能必须告诉模型"相对路径以哪个目录为根"。"""
    block = skill_loader.build_skills_prompt(
        [
            {
                "name": "x",
                "content": "运行 scripts/a.py",
                "description": "d",
                "root": "C:/runtime/x",
            }
        ],
        query="@x",
    )
    assert "C:/runtime/x" in block
    assert "scripts/" in block


# ─── 表 → 实验：来源与指纹可审计 ──────────────────────────────────────


def test_build_skill_block_marks_db_source(monkeypatch):
    from harness import planning as experiments

    monkeypatch.setattr(
        experiments,
        "load_skill_sources",
        lambda agent_type="plan_agent", source="files": [
            {"name": "plan-writing", "content": "方案写作契约", "display_name": "方案写作", "aliases": []}
        ],
    )
    block, meta = experiments.build_skill_block("设计短链服务", source="db")
    assert block
    assert meta["skill_source"] == "db"
    assert len(meta["skills_sha256"]) == 16


def test_build_skill_block_falls_back_to_files_when_db_fails(monkeypatch):
    from harness import planning as experiments

    calls: list[str] = []

    def fake_load(agent_type="plan_agent", source="files"):
        calls.append(source)
        if source == "db":
            raise RuntimeError("db down")
        return [{"name": "plan-writing", "content": "正文", "display_name": "x", "aliases": []}]

    monkeypatch.setattr(experiments, "load_skill_sources", fake_load)
    block, meta = experiments.build_skill_block("设计短链服务", source="db")
    assert block
    # 回退必须如实标成 files，不能继续声称用了表
    assert meta["skill_source"] == "files"
    assert calls == ["db", "files"]


def test_load_skill_sources_rejects_unknown_source():
    from harness import planning as experiments

    try:
        experiments.load_skill_sources("plan_agent", source="redis")
    except ValueError as exc:
        assert "redis" in str(exc)
    else:  # pragma: no cover - 明确失败路径
        raise AssertionError("未知来源必须报错，不能静默回退")
