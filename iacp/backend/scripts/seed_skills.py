"""把 `seeds/skills-seed.json` 导入 skill_configs 表（技能的唯一运行时真源）。

定位（两层归属，别混）：

1. `skill_configs` 表是**运行时真源**：`load_enabled_skills`、`/api/v1/skills`、
   前端技能管理页和需求输入框的 `@技能名` 全部只读这张表；
2. `backend/seeds/skills-seed.json` 是**初始化快照**：新库建库时的一次性导入物，
   由表导出而成（`python scripts/export_skills_seed.py`），不参与任何运行时读取。

`backend/skills/` 目录已删除：技能正文与附属文件全部在表里（`content` /
`config.files`），仓库不再保留第二份提示词。

本脚本只做"快照 → 表"的同步，且**不夺权**：
- 已有行只更新正文/显示名/简介，并把表里缺的 `agent_types` / `core_for` / `files` 补上；
- 表里已经配过的 `agent_types` / `core_for` / `enabled` / `files` 一律不覆盖——
  否则运营在前端关掉的技能会被下一次 seed 悄悄打开，等于前端控制失效。

用法：
    python scripts/seed_skills.py            # 同步（新建 + 更新正文）
    python scripts/seed_skills.py --check    # 只读比对，有漂移则退出码 1
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.skill_loader import CORE_SKILLS, DEFAULT_AGENT_TYPES  # noqa: E402
from app.db import async_session, engine  # noqa: E402
from app.models.skill import SkillConfig  # noqa: E402

SEED = Path(__file__).resolve().parents[1] / "seeds" / "skills-seed.json"
# 表里多出来的自建技能不算漂移：它们在前端建、没有对应快照条目
IGNORED_PREFIX = "demo-skill-"


def _normalize_roles(value: object) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def files_digest(files: object) -> str:
    """附属文件清单的稳定指纹：按路径排序后对"路径 + 内容长度 + 内容"取 sha256。"""
    if not isinstance(files, dict) or not files:
        return ""
    h = hashlib.sha256()
    for key in sorted(files):
        value = files[key]
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        h.update(key.encode("utf-8"))
        h.update(b"\0")
        h.update(text.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def load_seed(path: Path | None = None) -> list[dict]:
    """读初始化快照，补齐角色映射缺省值（老快照可能没写这两个键）。"""
    seed_path = path or SEED
    if not seed_path.is_file():
        raise SystemExit(f"技能初始化快照不存在: {seed_path}")
    payload = json.loads(seed_path.read_text(encoding="utf-8"))
    skills = payload.get("skills") if isinstance(payload, dict) else None
    if not isinstance(skills, list) or not skills:
        raise SystemExit(f"技能初始化快照为空或格式不对: {seed_path}")
    items: list[dict] = []
    for raw in skills:
        config = dict(raw.get("config") or {})
        name = str(raw["name"]).strip()
        config.setdefault("agent_types", _normalize_roles(DEFAULT_AGENT_TYPES.get(name)))
        config.setdefault(
            "core_for",
            [role for role, names in CORE_SKILLS.items() if name in names],
        )
        config["agent_types"] = _normalize_roles(config.get("agent_types"))
        config["core_for"] = _normalize_roles(config.get("core_for"))
        items.append(
            {
                "name": name,
                "display_name": str(raw.get("display_name") or name),
                "description": str(raw.get("description") or ""),
                "content": str(raw.get("content") or "").strip(),
                "config": config,
            }
        )
    return items


def merge_config(existing: dict | None, parsed: dict) -> dict:
    """把快照里的默认配置并进表行，但不覆盖表里已有的键（表优先于快照）。"""
    config = dict(existing) if isinstance(existing, dict) else {}
    config.setdefault("agent_types", parsed["config"]["agent_types"])
    config.setdefault("core_for", parsed["config"]["core_for"])
    if parsed["config"].get("files") and not config.get("files"):
        config["files"] = parsed["config"]["files"]
    return config


def diff_snapshots(files: list[dict], rows: list[dict]) -> dict:
    """比对"快照侧"与"表侧"，返回漂移清单（供 --check 与测试复用）。"""
    by_name = {row["name"]: row for row in rows}
    file_names = {item["name"] for item in files}
    missing_in_db = sorted(file_names - set(by_name))
    extra_in_db = sorted(name for name in set(by_name) - file_names if not name.startswith(IGNORED_PREFIX))
    content_drift: list[str] = []
    config_drift: list[dict] = []
    files_drift: list[dict] = []
    for item in files:
        row = by_name.get(item["name"])
        if not row:
            continue
        if (row.get("content") or "").strip() != item["content"]:
            content_drift.append(item["name"])
        row_config = row.get("config") or {}
        if not isinstance(row_config, dict):
            row_config = {}
        row_agent_types = _normalize_roles(row_config.get("agent_types"))
        row_core_for = _normalize_roles(row_config.get("core_for"))
        if row_agent_types != item["config"]["agent_types"] or row_core_for != item["config"]["core_for"]:
            config_drift.append(
                {
                    "name": item["name"],
                    "seed": {
                        "agent_types": item["config"]["agent_types"],
                        "core_for": item["config"]["core_for"],
                    },
                    "db": {"agent_types": row_agent_types, "core_for": row_core_for},
                }
            )
        seed_files = item["config"].get("files") or {}
        if seed_files and files_digest(seed_files) != files_digest(row_config.get("files")):
            files_drift.append(
                {
                    "name": item["name"],
                    "seed_files": len(seed_files),
                    "db_files": len(row_config.get("files") or {}),
                }
            )
    return {
        "seed_skills": len(files),
        "db_rows": len(rows),
        "missing_in_db": missing_in_db,
        "extra_in_db": extra_in_db,
        "content_drift": sorted(content_drift),
        "config_drift": config_drift,
        "files_drift": files_drift,
        "clean": not (missing_in_db or content_drift or config_drift or files_drift),
    }


async def _read_rows(db) -> list[dict]:
    result = await db.execute(select(SkillConfig).order_by(SkillConfig.name))
    return [
        {
            "name": row.name,
            "content": row.content,
            "enabled": row.enabled,
            "config": row.config or {},
        }
        for row in result.scalars().all()
    ]


async def sync(files: list[dict]) -> tuple[int, int]:
    created = updated = 0
    async with async_session() as db:
        for data in files:
            existing = (
                await db.execute(select(SkillConfig).where(SkillConfig.name == data["name"]))
            ).scalar_one_or_none()
            if existing:
                existing.display_name = data["display_name"]
                existing.description = data["description"]
                existing.content = data["content"]
                # 关键：不碰 enabled。前端关掉的技能必须保持关闭，seed 不能替用户决定。
                existing.config = merge_config(existing.config, data)
                updated += 1
            else:
                db.add(
                    SkillConfig(
                        name=data["name"],
                        display_name=data["display_name"],
                        description=data["description"],
                        content=data["content"],
                        enabled=True,
                        config=merge_config({}, data),
                    )
                )
                created += 1
        await db.commit()
    return created, updated


async def check(files: list[dict]) -> dict:
    async with async_session() as db:
        rows = await _read_rows(db)
    return diff_snapshots(files, rows)


async def main() -> None:
    files = load_seed()

    if "--check" in sys.argv[1:]:
        report = await check(files)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        await engine.dispose()
        if not report["clean"]:
            # 漂移意味着"表里跑的不是仓库快照这一版"，必须让人看见，不能静默通过
            raise SystemExit(1)
        print("技能表与 seeds/skills-seed.json 一致")
        return

    created, updated = await sync(files)
    await engine.dispose()
    print(f"技能导入完成：新增 {created}，更新 {updated}，共 {len(files)} 个")


if __name__ == "__main__":
    asyncio.run(main())
