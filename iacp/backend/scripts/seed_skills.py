"""把仓库内 `.trae/skills/*/SKILL.md` 导入 skill_configs 表。

用于 CI 与全新环境：后端启动后技能库本来就是空表，集成测试里
`load_enabled_skills` 会断言"库非空"，没有这一步会直接失败。
脚本按名称幂等 upsert，不覆盖已有 config（agent_types / triggers 等）。
"""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import yaml
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.deps import async_session, engine  # noqa: E402
from app.models.skill import SkillConfig  # noqa: E402

ROOT = Path(__file__).resolve().parents[3] / ".trae" / "skills"
FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def parse_skill(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    match = FRONTMATTER.match(text)
    meta = {}
    body = text
    if match:
        meta = yaml.safe_load(match.group(1)) or {}
        body = text[match.end() :]
    name = str(meta.get("name") or path.parent.name).strip()
    return {
        "name": name,
        "display_name": str(meta.get("display_name") or name),
        "description": str(meta.get("description") or ""),
        "content": body.strip(),
    }


async def main() -> None:
    if not ROOT.is_dir():
        raise SystemExit(f"技能目录不存在: {ROOT}")

    files = sorted(ROOT.glob("*/SKILL.md"))
    if not files:
        raise SystemExit(f"没有找到 SKILL.md: {ROOT}")

    created = updated = 0
    async with async_session() as db:
        for path in files:
            data = parse_skill(path)
            existing = (
                await db.execute(select(SkillConfig).where(SkillConfig.name == data["name"]))
            ).scalar_one_or_none()
            if existing:
                existing.display_name = data["display_name"]
                existing.description = data["description"]
                existing.content = data["content"]
                existing.enabled = True
                updated += 1
            else:
                db.add(
                    SkillConfig(
                        name=data["name"],
                        display_name=data["display_name"],
                        description=data["description"],
                        content=data["content"],
                        enabled=True,
                        config={},
                    )
                )
                created += 1
        await db.commit()

    await engine.dispose()
    print(f"技能导入完成：新增 {created}，更新 {updated}，共 {len(files)} 个")


if __name__ == "__main__":
    asyncio.run(main())
