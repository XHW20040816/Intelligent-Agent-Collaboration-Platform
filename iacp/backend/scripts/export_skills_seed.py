"""把 skill_configs 表导出成 `seeds/skills-seed.json`（初始化快照）。

方向说明：表是运行时真源，快照是"表 → 文件"的导出物，只用于新环境建库时一次性导入
（`scripts/seed_skills.py`）。运行时不读这个文件，所以它不会和表形成双源。

用法：
    python scripts/export_skills_seed.py            # 覆盖写 seeds/skills-seed.json
    python scripts/export_skills_seed.py --check    # 只比对，不写；有差异退出码 1
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import async_session, engine  # noqa: E402
from app.models.skill import SkillConfig  # noqa: E402

SEED = Path(__file__).resolve().parents[1] / "seeds" / "skills-seed.json"
IGNORED_PREFIX = "demo-skill-"


def _payload(rows: list[SkillConfig]) -> dict:
    skills = []
    for row in sorted(rows, key=lambda r: r.name):
        if row.name.startswith(IGNORED_PREFIX):
            continue
        skills.append(
            {
                "name": row.name,
                "display_name": row.display_name,
                "description": row.description,
                "content": row.content,
                "config": row.config or {},
            }
        )
    return {"version": 1, "skills": skills}


async def _load_rows() -> list[SkillConfig]:
    async with async_session() as db:
        return list((await db.execute(select(SkillConfig))).scalars().all())


async def main() -> None:
    rows = await _load_rows()
    await engine.dispose()
    payload = _payload(rows)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    if "--check" in sys.argv[1:]:
        current = SEED.read_text(encoding="utf-8") if SEED.is_file() else ""
        if current != text:
            print(f"快照与技能表不一致：{SEED}")
            raise SystemExit(1)
        print(f"快照与技能表一致（{len(payload['skills'])} 个技能）")
        return

    SEED.parent.mkdir(parents=True, exist_ok=True)
    SEED.write_text(text, encoding="utf-8")
    chars = sum(len(item["content"]) for item in payload["skills"])
    print(
        f"已导出 {len(payload['skills'])} 个技能（正文 {chars} 字符，"
        f"文件 {SEED.stat().st_size / 1024:.1f} KB）→ {SEED}"
    )


if __name__ == "__main__":
    asyncio.run(main())
