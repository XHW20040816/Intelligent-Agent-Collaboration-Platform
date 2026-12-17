"""技能注入审计（离线，不调模型）：默认注入点什么、其余技能怎么被发现。

回答三个答辩问题，不需要 API Key：

1. 每个角色默认注入哪几个技能包？（生产口径 = `CORE_SKILLS`）
2. 其余技能包靠什么被发现？——末尾触发词索引，带一句 description
   （`SKILL_INDEX_MAX_CHARS` 上限内，超出按整条丢弃并提示剩余项数）
3. 需求里写了 `@技能名` 之后，提示词从多少字符涨到多少？

口径：技能源读 `iacp/backend/seeds/skills-seed.json`（`skill_configs` 表的导出快照，
运行时唯一真源是表；`backend/skills/` 目录已删除），因此这里的数字与库里的
description/正文一致；不读数据库，所以没有 PostgreSQL 也能跑。

用法：
    cd iacp/backend && python ../scripts/skill_injection_audit.py \
        --out ../experiments/results/skill-injection/audit.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

SKILLS_SEED = BACKEND_DIR / "seeds" / "skills-seed.json"
_SAMPLE_TASK = "设计一个哈希短链服务，要求限流、统计与失败降级"


def load_skills() -> list[dict]:
    from app.core.skill_loader import DEFAULT_AGENT_TYPES

    if not SKILLS_SEED.is_file():
        return []
    payload = json.loads(SKILLS_SEED.read_text(encoding="utf-8"))
    skills: list[dict] = []
    for item in payload.get("skills") or []:
        body = str(item.get("content") or "").strip()
        name = str(item.get("name") or "").strip()
        if not name or not body:
            continue
        config = item.get("config") or {}
        skills.append(
            {
                "name": name,
                "content": body,
                "display_name": item.get("display_name") or name,
                "description": item.get("description") or "",
                "aliases": [],
                "agent_types": config.get("agent_types") or DEFAULT_AGENT_TYPES.get(name),
            }
        )
    return skills


def audit_agent_type(agent_type: str, skills: list[dict]) -> dict:
    from app.core.skill_loader import (
        CORE_SKILLS,
        SKILL_CONTENT_MAX_CHARS,
        build_skills_prompt,
        skill_contract_conflicts,
    )

    available = [s for s in skills if not s["agent_types"] or agent_type in s["agent_types"]]
    core = [n for n in CORE_SKILLS.get(agent_type, ()) if any(s["name"] == n for s in available)]
    default_prompt = build_skills_prompt(available, query=_SAMPLE_TASK, priority=core)
    with_trigger = build_skills_prompt(
        available, query=f"{_SAMPLE_TASK} @{available[0]['name']}", priority=core
    ) if available else ""
    # 交付契约守卫的实际效果：核心技能里有没有被拦下的、哪些技能只能靠 @ 触发
    conflicts = {
        s["name"]: skill_contract_conflicts(s["content"])
        for s in available
        if skill_contract_conflicts(s["content"])
    }
    return {
        "available_skills": len(available),
        "default_injected": core,
        "default_prompt_chars": len(default_prompt),
        "prompt_with_one_trigger_chars": len(with_trigger),
        "trigger_index_present": "触发词索引" in default_prompt,
        "per_skill_cap_chars": SKILL_CONTENT_MAX_CHARS,
        "needs_explicit_trigger": [
            s["name"] for s in available if s["name"] not in core
        ],
        "contract_conflicts": conflicts,
        "core_blocked_by_guard": [n for n in core if n in conflicts],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="技能注入审计（离线）")
    parser.add_argument(
        "--out",
        default=str(BACKEND_DIR.parent / "experiments" / "results" / "skill-injection" / "audit.json"),
    )
    args = parser.parse_args()

    from app.core.skill_loader import SKILL_INDEX_MAX_CHARS, SKILLS_PROMPT_MAX_CHARS

    skills = load_skills()
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "skills_dir": str(BACKEND_DIR / "skills"),
        "skill_count": len(skills),
        "budgets": {
            "skills_prompt_max_chars": SKILLS_PROMPT_MAX_CHARS,
            "index_max_chars": SKILL_INDEX_MAX_CHARS,
        },
        "agent_types": {
            t: audit_agent_type(t, skills) for t in ("plan_agent", "code_agent", "test_agent", "review_agent")
        },
        "note": (
            "默认只注入 CORE_SKILLS；其余技能靠末尾索引（@名字 + 一句说明）被发现，"
            "用户写 @技能名 才注入全文。本审计只证明机制与成本，不代表技能的效果；"
            "效果口径见 baseline_rubric_skill 臂（run_experiments.py --with-skills）。"
        ),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for agent_type, row in report["agent_types"].items():
        print(
            f"[{agent_type}] 可用 {row['available_skills']} 项 / 默认注入 {len(row['default_injected'])} "
            f"({','.join(row['default_injected'])}) / 默认提示词 {row['default_prompt_chars']} 字符 / "
            f"需显式触发 {len(row['needs_explicit_trigger'])} 项"
        )
    print(f"写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
