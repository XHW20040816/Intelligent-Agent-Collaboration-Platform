"""归因阶梯臂（技能 / 模型混合）的机制测试：全部离线假模型。

断言的是"实验装置正确"而非效果：技能臂必须真的换入技能块并把 backend
标成 *-skill；混合臂必须按角色分发调用、把 role_models/role_usage 落盘、
且判定器保持单一（judge_model 与其它臂同源）；缺 role_models 时显式报错。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import planning as experiments

_ACCEPT = (
    '{"accepted": true, "diagnosis": "", "repair_suggestions": [], '
    '"dimensions": {"data_consistency": true, "idempotency": true, '
    '"failure_handling": true, "observability": true}}'
)
_PLAN = (
    "第1阶段：存储与数据模型（哈希前缀短链表）\n"
    "第2阶段：限流与统计链路，含令牌桶与分片计数\n"
    "第3阶段：上线演练与验收，含灰度与回滚"
)
_TASK = {
    "task_id": "ladder-001",
    "topic": "设计哈希短链服务",
    "context": "日请求 1e7，短码 6 位，需要过期与统计。",
    "quality_dimensions": ["data_consistency", "idempotency"],
}


def _skill_seed(tmp_path: Path) -> Path:
    """最小技能快照（`seeds/skills-seed.json` 的结构）：技能源现在只有这一份文件。"""
    payload = {
        "version": 1,
        "skills": [
            {
                "name": name,
                "display_name": name,
                "description": "离线测试技能",
                "content": body,
                "config": {"agent_types": [], "core_for": []},
            }
            for name, body in (
                ("plan-writing", "# 分阶段方案\n每阶段写目标、关键机制与验收口径。"),
                ("brainstorming", "# 头脑风暴\n先列约束，再列方案。"),
                ("writing-plans", "# 写计划\n每阶段给出验收口径。"),
                ("karpathy-guidelines", "# 编码准则\n小步提交，先测后用。"),
            )
        ],
    }
    path = tmp_path / "skills-seed.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _fake(label: str):
    """按提示词角色返回：审查者给 ACCEPT JSON，其余给分阶段方案。"""
    calls = {"n": 0, "prompts": []}

    async def call(messages: list[dict]) -> str:
        calls["n"] += 1
        calls["prompts"].append(str(messages[0].get("content") or ""))
        content = str(messages[-1].get("content") or "")
        if "请严格按四个质量维度" in content:
            return _ACCEPT
        if "请给出结论" in content:
            return '{"accepted": true, "blockers": [], "dimensions": {}}'
        return _PLAN

    call.model_name = label
    call.calls = calls
    return call


def _records(out: Path, arm: str) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out.rglob(f"*{arm}.json"))]


@pytest.mark.asyncio
async def test_extension_skill_arm_injects_skill_block(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    out = tmp_path / "out"
    judge = _fake("deepseek-v4-pro")
    summary = await experiments.run_planning_experiment(
        judge,
        out,
        tasks=[_TASK],
        max_rounds=1,
        arms=["baseline_rubric", "extension_skill"],
    )
    recs = _records(out, "extension_skill")
    assert len(recs) == 1
    rec = recs[0]
    assert rec["backend"] == "builtin-debate-skill"
    assert rec["skill_block_chars"] > 0
    assert rec["skills"]["core_skills"] == ["plan-writing"]
    # 技能块前置到 system prompt：回路臂的规划者提示词必须以技能块开头
    assert any(p.startswith("## 可用技能") for p in judge.calls["prompts"])
    # 对照臂不带技能，两条臂只差技能块这一个维度
    rubric = _records(out, "baseline_rubric")[0]
    assert "skill_block_chars" not in rubric or rubric["skill_block_chars"] == 0
    assert summary["arms"]["extension_skill"]["first_pass_rate"] >= 0.0


@pytest.mark.asyncio
async def test_extension_mixed_skill_routes_roles_and_records_models(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    out = tmp_path / "out"
    judge = _fake("deepseek-v4-pro")
    role_models = {"planner": _fake("deepseek-v4-pro"), "reviewer": _fake("qwen-flash")}
    summary = await experiments.run_planning_experiment(
        judge,
        out,
        tasks=[_TASK],
        max_rounds=1,
        arms=["extension_mixed_skill"],
        role_models=role_models,
    )
    rec = _records(out, "extension_mixed_skill")[0]
    assert rec["backend"] == "builtin-debate-mixed-skill"
    assert rec["role_models"] == {"planner": "deepseek-v4-pro", "reviewer": "qwen-flash"}
    assert rec["judge_model"] == "deepseek-v4-pro", "判定器必须与其它臂同源"
    assert set(rec["role_usage"]) == {"planner", "reviewer"}
    assert rec["role_usage"]["reviewer"]["model_calls"] == 1
    # 规划者与审查者确实走了不同模型
    assert role_models["planner"].calls["n"] >= 1
    assert role_models["reviewer"].calls["n"] >= 1
    assert summary["model_mix"]["extension_mixed_skill"]["role_models"] == rec["role_models"]
    # 判定调用记在 judge 上，角色计数器里不应混入
    assert judge.calls["n"] == 1


@pytest.mark.asyncio
async def test_mixed_arm_without_role_models_fails_loudly(tmp_path):
    out = tmp_path / "out"
    with pytest.raises(RuntimeError, match="role_models"):
        await experiments.run_planning_experiment(
            _fake("deepseek-v4-pro"),
            out,
            tasks=[_TASK],
            max_rounds=1,
            arms=["extension_mixed_skill"],
        )


@pytest.mark.asyncio
async def test_judge_model_recorded_separately_when_base_differs(tmp_path, monkeypatch):
    """换基座不换裁判：判定器换了模型时，judge_model / judge_usage 各记各的。

    基座取 flash、判定取 v4-pro：两者标签不同，把生成模型写成 judge_model 会立刻失败。
    若生成与判定同型号（v4-pro 生成 + v4-pro 判定），该错误无法被断言发现。
    """
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    out = tmp_path / "out"
    base = _fake("deepseek-flash")
    judge = _fake("deepseek-v4-pro")
    await experiments.run_planning_experiment(
        base,
        out,
        tasks=[_TASK],
        max_rounds=1,
        arms=["baseline_rubric", "extension_mixed_skill"],
        role_models={"planner": _fake("deepseek-flash"), "reviewer": _fake("deepseek-v4-pro")},
        judge_call=judge,
    )

    for arm in ("baseline_rubric", "extension_mixed_skill"):
        rec = _records(out, arm)[0]
        assert rec["judge_model"] == "deepseek-v4-pro", f"{arm} 的裁判标签被写成了生成模型"
        assert rec["judge_usage"]["model_calls"] >= 1, "判定开销必须单独留一份"
    # 判定调用只落在 judge 上，不混进生成侧
    assert base.calls["n"] >= 1
    assert judge.calls["n"] == 2, "两条臂各判一次"


@pytest.mark.asyncio
async def test_judge_falls_back_to_base_model_when_not_given(tmp_path, monkeypatch):
    """不传 judge_call 时判定沿用基座，judge_model 与 usage 仍要写全（老口径兼容）。"""
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    out = tmp_path / "out"
    base = _fake("deepseek-flash")
    await experiments.run_planning_experiment(
        base,
        out,
        tasks=[_TASK],
        max_rounds=1,
        arms=["baseline_rubric"],
    )
    rec = _records(out, "baseline_rubric")[0]
    assert rec["judge_model"] == "deepseek-flash"
    assert "judge_usage" not in rec, "判定与生成同模型时不该拆出独立 judge_usage"
    assert rec["usage"]["model_calls"] == base.calls["n"]
