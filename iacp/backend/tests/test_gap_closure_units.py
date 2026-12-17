"""补齐机制的单元测试：技能可发现性、模型混合臂、Flash 学习闭环、嵌套团队信封。

全部离线（假模型 / 假会话），验证的是**机制正确性**，不是效果数字：
- 技能：索引带说明、预算紧张时索引不被正文挤掉；
- 模型混合：角色路由真的把规划者/审查者分发到不同调用函数，记录里留下
  `role_models` 与按角色拆分的成本；
- Flash 闭环：待整理证据不到配额不提炼、到了才提炼（不把 flash 成本打爆）；
- IoA：信封能带嵌套团队字段，仍能通过 Pydantic 校验。
"""
from __future__ import annotations

import json

import pytest

from app.core import knowledge_base, skill_loader
from app.core.ioa_protocol import Performative, create_envelope, validate_envelope
from app.pro.extensions import plan_with_review
from harness import planning as experiments

# ─── 技能：索引带说明 + 预算预留 ─────────────────────────────────────


def _skill(name: str, content: str, description: str = "") -> dict:
    return {
        "name": name,
        "content": content,
        "display_name": name,
        "description": description,
        "aliases": [],
    }


def test_trigger_index_carries_one_line_description():
    skills = [
        _skill("ui-ux-pro-max", "U" * 50, "前端界面设计与交互稿生成"),
        _skill("writing-plans", "W" * 50, "把需求拆成可验收的分阶段计划"),
    ]
    index = skill_loader._trigger_index(skills)
    assert "@ui-ux-pro-max" in index and "前端界面设计" in index
    assert "@writing-plans" in index and "分阶段计划" in index


def test_trigger_index_truncates_whole_entries(monkeypatch):
    monkeypatch.setattr(skill_loader, "SKILL_INDEX_MAX_CHARS", 80)
    skills = [_skill(f"s{i}", "x", "说明" * 10) for i in range(20)]
    index = skill_loader._trigger_index(skills)
    assert len(index) <= 80 + 20
    assert "其余" in index, "超预算时要明说还有几项没列，而不是静默截断"


def test_index_survives_dense_budget(monkeypatch):
    """正文几乎吃满预算时，索引仍要出现在 prompt 里（否则又回到'只认识核心技能'）。"""
    skills = [_skill("core-a", "A" * 3000), _skill("core-b", "B" * 3000)]
    prompt = skill_loader.build_skills_prompt(
        skills, query="做点事", priority=("core-a",), max_chars=6500
    )
    assert "### core-a" in prompt
    assert "触发词索引" in prompt
    assert "@core-b" in prompt.split("触发词索引")[-1]


# ─── 模型混合：角色路由 ─────────────────────────────────────────────


def _labeled(calls: list, label: str, reply: str):
    async def call(messages: list[dict]) -> str:
        calls.append((label, messages[-1]["content"][:40]))
        return reply

    call.model_name = label
    return call


PLAN_OK = "阶段一：存储与数据模型\n阶段二：限流与统计\n阶段三：上线演练"
REVIEW_OK = (
    '{"accepted": true, "dimensions": {"data_consistency": true, "idempotency": true, '
    '"failure_handling": true, "observability": true}, "diagnosis": "", '
    '"repair_suggestions": []}'
)


@pytest.mark.asyncio
async def test_role_router_splits_planner_and_reviewer():
    calls: list = []
    planner = _labeled(calls, "pro", PLAN_OK)
    reviewer = _labeled(calls, "qwen", REVIEW_OK)

    def router(role: str):
        return {"任务规划者": planner, "审查者": reviewer}[role]

    result = await plan_with_review(
        "设计哈希短链服务",
        "背景",
        planner,
        max_rounds=1,
        required_dimensions=["failure_handling"],
        role_router=router,
    )
    assert result["backend"] == "builtin-debate-mixed"
    assert result["autogen_enabled"] is False
    labels = [label for label, _ in calls]
    assert labels[0] == "pro", "首轮规划必须落到 planner 模型"
    assert "qwen" in labels, "审查必须落到 reviewer 模型"


@pytest.mark.asyncio
async def test_reviewer_rejection_is_passed_back_to_planner_model():
    calls: list = []
    planner = _labeled(calls, "pro", PLAN_OK)
    reject = '{"accepted": false, "dimensions": {"failure_handling": false}, "diagnosis": "缺降级"}'
    reviewer = _labeled(calls, "qwen", reject)

    def router(role: str):
        return {"任务规划者": planner, "审查者": reviewer}[role]

    await plan_with_review(
        "设计哈希短链服务",
        "背景",
        planner,
        max_rounds=1,
        required_dimensions=["failure_handling"],
        role_router=router,
    )
    # 规划 → 审查 → 修订（修订仍回 planner 模型）
    assert [label for label, _ in calls] == ["pro", "qwen", "pro"]


def test_load_model_assignment_maps_roles(tmp_path, monkeypatch):
    path = tmp_path / "assignment.json"
    path.write_text(
        json.dumps(
            {
                "assignment": {
                    "plan_agent": "deepseek-v4-pro",
                    "review_agent": "qwen-flash-2025-07-28",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(experiments, "ASSIGNMENT_PATH", path)
    roles = experiments.load_model_assignment()
    # repairer 与 planner 同角色（修订仍回规划模型），故映射成同一个模型
    assert roles == {
        "planner": "deepseek-v4-pro",
        "reviewer": "qwen-flash-2025-07-28",
        "repairer": "deepseek-v4-pro",
    }
    # 缺文件时返回空表而不是抛异常（实验照跑，只是没有混合臂）
    monkeypatch.setattr(experiments, "ASSIGNMENT_PATH", tmp_path / "missing.json")
    assert experiments.load_model_assignment() == {}


@pytest.mark.asyncio
async def test_mixed_arm_records_role_models_and_split_cost(tmp_path):
    calls: dict[str, int] = {"pro": 0, "qwen": 0, "judge": 0}

    def make(label: str, reply: str):
        async def call(messages: list[dict]) -> str:
            calls[label] += 1
            return reply

        call.model_name = label
        return call

    judge = make("judge", REVIEW_OK)
    judge.model_name = "judge-model"
    planner = make("pro", PLAN_OK)
    reviewer = make("qwen", REVIEW_OK)

    summary = await experiments.run_planning_experiment(
        judge,
        tmp_path,
        tasks=[{"task_id": "t1", "topic": "设计哈希短链服务", "context": "背景"}],
        arms=["extension", "extension_mixed"],
        role_models={"planner": planner, "reviewer": reviewer},
    )
    assert "extension_mixed" in summary["arms"]
    # 本仓库的 model_mix 按臂组织（extension_mixed / extension_mixed_skill 各一份），
    # 与 test_planning_ladder.py 的消费口径一致。
    mixed = summary["model_mix"]["extension_mixed"]
    assert mixed["role_models"] == {"planner": "pro", "reviewer": "qwen"}
    assert mixed["judge_model"] == "judge-model"
    rec = json.loads((tmp_path / f"{summary['run_id']}-t1-extension_mixed.json").read_text("utf-8"))
    assert rec["backend"] == "builtin-debate-mixed"
    assert rec["role_models"] == {"planner": "pro", "reviewer": "qwen"}
    assert rec["role_usage"]["reviewer"]["model_calls"] >= 1
    assert calls["pro"] >= 1 and calls["qwen"] >= 1


# ─── Flash 学习闭环：配额门控 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_pending_evidence_count_uses_known_ids(monkeypatch):
    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeDB:
        async def execute(self, stmt):
            return FakeResult([(["e1", "e2"],)])

    monkeypatch.setattr(
        knowledge_base.rag, "get_recent_evidence", lambda limit, owner: [{"id": "e1"}, {"id": "e3"}]
    )
    assert await knowledge_base.pending_evidence_count(FakeDB(), owner_id="u1") == 1
    monkeypatch.setattr(knowledge_base.rag, "get_recent_evidence", lambda limit, owner: [])
    assert await knowledge_base.pending_evidence_count(FakeDB(), owner_id="u1") == 0


@pytest.mark.asyncio
async def test_flash_worker_only_organizes_when_quota_reached(monkeypatch):
    from app.config import settings
    from app.workers import knowledge_worker

    calls = {"organized": 0, "pending": 0}
    state = {"pending": 0}

    async def fake_ingest(**kwargs):
        return "ev-1"

    async def fake_count(db, owner_id=None, window=30):
        calls["pending"] += 1
        return state["pending"]

    async def fake_organize(db, **kwargs):
        calls["organized"] += 1
        return []

    monkeypatch.setattr(knowledge_worker, "ingest_evidence", fake_ingest)
    monkeypatch.setattr(knowledge_base, "pending_evidence_count", fake_count)
    monkeypatch.setattr(knowledge_base, "organize_pending", fake_organize)
    monkeypatch.setattr(settings, "knowledge_auto_organize_enabled", True)
    monkeypatch.setattr(settings, "knowledge_auto_organize_min_evidence", 5)

    payload = {"description": "d", "output": {}, "owner_id": "", "runtime_profile": "flash"}
    state["pending"] = 2
    await knowledge_worker._handle({"payload": payload})
    assert calls["pending"] == 0 and calls["organized"] == 0, "未到配额不该触发提炼"

    # 关闭开关时即使配额满足也不提炼（默认半闭环口径不变）
    monkeypatch.setattr(settings, "knowledge_auto_organize_enabled", False)
    state["pending"] = 10
    await knowledge_worker._handle({"payload": payload})
    assert calls["organized"] == 0


# ─── IoA：嵌套团队信封 ────────────────────────────────────────────


def test_envelope_carries_nested_team_fields():
    env = create_envelope(
        "orch",
        "agent-1",
        "session-1",
        Performative.REQUEST,
        {"node": "n1"},
        team_id="team-t1/sub-1",
        parent_task_id="t1",
    )
    assert env["team_id"] == "team-t1/sub-1"
    assert env["parent_task_id"] == "t1"
    validated = validate_envelope(env)
    assert validated.team_id == "team-t1/sub-1"
    # 不带时字段不出现，旧信封口径保持不变
    plain = create_envelope("orch", "agent-1", "s", Performative.REQUEST, {})
    assert "team_id" not in plain and "parent_task_id" not in plain
