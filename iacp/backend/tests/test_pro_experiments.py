"""7.8 / 7.9 对照实验设施测试：任务集、指标计算、原始记录与故障注入。

全部使用离线假模型，验证实验机制的机械正确性（轮次上限、预算、
指标、记录落盘、失败样例保存）；真实模型结论由运行器实际执行后写入。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import settings
from harness import planning as experiments


def _fake_planning_model(fail_on_call: int | None = None):
    """确定性假模型：规划者给分阶段方案，审查者首轮 APPROVED；judged 同理。"""
    state = {"calls": 0}

    async def call(messages: list[dict]) -> str:
        state["calls"] += 1
        if fail_on_call is not None and state["calls"] >= fail_on_call:
            raise RuntimeError("injected model failure")
        content = str(messages[-1].get("content") or "")
        if "请严格按四个质量维度" in content:
            return (
                '{"accepted": true, "diagnosis": "", "repair_suggestions": [], '
                '"dimensions": {"data_consistency": true, "idempotency": true, '
                '"failure_handling": true, "observability": true}}'
            )
        if "请给出结论" in content:
            return '{"accepted": true, "blockers": [], "dimensions": {}}'
        return "第1阶段：存储选型与数据模型（阶段一：哈希前缀短链表）\n" "第2阶段：限流与统计链路\n第3阶段：上线演练"

    return call


_DOC_OUTLINE = "# 提纲\n## 概述\n## 认证\n## 接口\n## 错误码\n## 示例\n## 功能简介\n## 使用步骤\n## 注意事项\n## 常见问题\n## 背景\n## 架构\n## 关键设计\n## 失败处理\n## 监控\n## 适用范围\n## 快速判定\n## 常见故障\n## 恢复步骤\n## 升级路径"
_DOC_FINAL = (
    "# 任务文档\n## 概述\n本服务提供统一能力，返回 code/message/data 结构，适用于全部任务场景。\n"
    "## 认证\n使用 Bearer Token 认证，未认证返回 401。\n"
    "## 接口\nPOST /users 创建；GET /users/{id} 查询；PATCH 更新；DELETE 删除。\n"
    "## 错误码\n400 参数错误；401 未认证；404 不存在；409 冲突。\n"
    "## 示例\ncurl -X POST /users 示例如下，包含请求与响应。\n"
    "## 功能简介\n面向控制台用户的数据导出入口。\n"
    "## 使用步骤\n入口 → 选择格式 → 提交导出任务。\n"
    "## 注意事项\n单次导出上限 10 万行，任务异步执行。\n"
    "## 常见问题\n导出失败时先检查权限与行数限制。\n"
    "## 背景\n消息推送模块的演进背景与目标。\n"
    "## 架构\n长连接网关、推送调度器与设备注册中心三部分。\n"
    "## 关键设计\ndedup 与限流设计说明。\n"
    "## 失败处理\n失败重试与去重策略说明。\n"
    "## 监控\n推送成功率与延迟指标。\n"
    "## 适用范围\n部署流水线失败的一线排查。\n"
    "## 快速判定\n先看 Pod 事件与 Job 状态。\n"
    "## 常见故障\n镜像拉取、迁移、探针、HPA 四类。\n"
    "## 恢复步骤\n按故障类型逐项恢复并复验。\n"
    "## 升级路径\n无法恢复时升级到平台值班。\n"
)


def _fake_document_model():
    async def call(messages: list[dict]) -> str:
        content = str(messages[-1].get("content") or "")
        if "请输出文档提纲" in content:
            return _DOC_OUTLINE
        if "请输出完整正文" in content:
            return _DOC_FINAL
        if "请指出结构" in content:
            return "结构完整，建议补充错误码对照表。"
        if "请输出修订后的最终" in content:
            return _DOC_FINAL
        if "请输出完整文档" in content:
            return _DOC_FINAL
        return _DOC_FINAL

    return call


@pytest.mark.asyncio
async def test_planning_experiment_mechanics(tmp_path: Path):
    summary = await experiments.run_planning_experiment(_fake_planning_model(), tmp_path, max_rounds=2)
    assert summary["kind"] == "planning"
    assert summary["tasks_total"] >= 3
    ext = summary["arms"]["extension"]
    base = summary["arms"]["baseline"]
    # 假模型下扩展首轮即通过：一次通过率应为 1.0
    assert ext["first_pass_rate"] == 1.0
    assert ext["pass_rate"] == 1.0
    assert base["pass_rate"] == 1.0
    # 成本指标：单位成功任务成本已计算
    assert ext["cost_per_accepted"] is not None and ext["cost_per_accepted"] > 0
    # 原始记录逐任务落盘，含 transcript 与结构评价
    records = list(tmp_path.glob("*.json"))
    assert len(records) >= summary["tasks_total"] * 2 + 1
    ext_record = next(json.loads(p.read_text(encoding="utf-8")) for p in records if p.name.endswith("-extension.json"))
    assert ext_record["backend"] in ("builtin-debate", "autogen-agentchat")
    assert "plan" in ext_record and ext_record["plan"]


@pytest.mark.asyncio
async def test_planning_round_limit_enforced(tmp_path: Path):
    """审查者永不同意时：轮次恰好等于上限且调用次数有界（7.8 终止条件）。"""

    async def never_approve(messages: list[dict]) -> str:
        content = str(messages[-1].get("content") or "")
        if "请严格按四个质量维度" in content:
            return '{"accepted": false, "diagnosis": "缺少回滚方案", "repair_suggestions": ["补充回滚"]}'
        if "请给出结论" in content:
            return '{"accepted": false, "blockers": ["缺少回滚方案"], "dimensions": {}}'
        return "第1阶段：存储\n第2阶段：限流"

    await experiments.run_planning_experiment(
        never_approve, tmp_path, tasks=[{"task_id": "t1", "topic": "x", "context": "y"}], max_rounds=2
    )
    records = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*-extension.json")]
    assert records[0]["rounds"] == 2  # 最大轮次生效
    assert records[0]["accepted"] is False
    assert records[0]["backend"] == "builtin-debate"


@pytest.mark.asyncio
async def test_planning_failure_injection_saved(tmp_path: Path):
    """模型故障注入：失败样例完整保存，summary 记录 failed 数。"""
    summary = await experiments.run_planning_experiment(
        _fake_planning_model(fail_on_call=2), tmp_path, tasks=[{"task_id": "t1", "topic": "x", "context": "y"}]
    )
    assert summary["arms"]["baseline"]["failed"] + summary["arms"]["extension"]["failed"] >= 1
    records = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*.json")]
    errors = [r for r in records if r.get("error")]
    assert errors and "injected model failure" in errors[0]["error"]


@pytest.mark.asyncio
async def test_document_experiment_mechanics(tmp_path: Path):
    summary = await experiments.run_document_experiment(_fake_document_model(), tmp_path)
    assert summary["kind"] == "document"
    ext = summary["arms"]["extension"]
    # 假模型输出包含全部必需章节：结构通过率 1.0
    assert ext["pass_rate"] == 1.0
    assert ext["cost_per_accepted"] is not None
    records = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*-extension.json")]
    rec = records[0]
    assert rec["backend"] in ("builtin-flow", "crewai")
    assert rec["stages"] == ["outline", "draft", "review", "revise"]
    # 阶段输出逐阶段保存（7.9：阶段状态可追溯）
    assert len(rec["stage_outputs"]) == 4


def test_dataset_file_contract():
    ds = experiments.load_datasets()
    assert ds["dataset_version"] == "exp-ds-v4"
    # 7.8：任务集必须包含多轮分歧空间提示
    assert len(ds["planning_tasks"]) >= 3
    assert all("divergence_hint" in t for t in ds["planning_tasks"])
    # 质量陷阱题必须带 quality_dimensions（判定器按维度审查的依据）
    quality = [t for t in ds["planning_tasks"] if t["task_id"].startswith("plan-quality-")]
    assert quality, "评测集必须包含质量陷阱题，否则编排无提升空间"
    assert all(t.get("quality_dimensions") for t in quality)
    # 7.9：文档任务必须带必需章节（结构校验依据）
    assert all(t.get("required_sections") for t in ds["document_tasks"])


def test_deterministic_judges():
    plan = "第1阶段：完成存储选型与数据模型设计，输出建表语句。\n第2阶段：完成限流与统计链路实现。\n第3阶段：上线演练。"
    assert experiments.judge_plan_structure(plan)["passed"]
    assert not experiments.judge_plan_structure("太短")["passed"]
    # 中文序号标题同样算分阶段结构（避免因标题措辞造成假阴性）
    zh_plan = (
        "## 一、目标与范围\n本方案覆盖多租户短链服务的核心能力。\n"
        "## 二、技术方案\n存储与限流选型如下。\n"
        "## 三、关键路径\n按周排期推进。\n"
    )
    assert experiments.judge_plan_structure(zh_plan)["passed"]
    # 阿拉伯数字标题与周排期同样是分阶段结构（编排臂实际使用这种写法）
    num_plan = (
        "## 1. 总体架构与数据模型\n存储选型如下。\n"
        "## 2. 数据一致性机制\n发号器与幂等键如下。\n"
        "## 3. 失败处理\n超时与降级如下。\n"
        "## 4. 周计划\nW1 冻结接口，W2 实现核心链路。\n"
    )
    assert experiments.judge_plan_structure(num_plan)["passed"]
    doc = experiments.judge_document_structure("# 标题\n## 概述\n" + "内容" * 60, required_sections=["概述"])
    assert doc["passed"]
    assert not experiments.judge_document_structure("无章节短文", required_sections=["概述"])["passed"]


# ─── 扩展真实后端门控与诚实标签（7.8 / 7.9） ─────────────────────────


class _FakeModelConfig:
    provider = "openai"
    api_key = "sk-test"
    base_url = "http://localhost:11434/v1"
    model = "fake-model"


@pytest.mark.asyncio
async def test_plan_with_review_real_autogen_backend(monkeypatch):
    from app.pro import extensions

    async def fake_autogen(topic, context, model_config, rounds_limit, budget_chars, **kwargs):
        assert model_config is not None
        return {
            "plan": "第1阶段：a\n第2阶段：b",
            "rounds": 1,
            "accepted": True,
            "backend": "autogen-agentchat",
            "model_calls": 2,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "review_notes": "APPROVED",
            "transcript": [{"source": "iacp_planner", "content": "plan"}],
        }

    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(extensions, "autogen_available", lambda: True)
    monkeypatch.setattr(extensions, "_plan_with_autogen", fake_autogen)
    result = await extensions.plan_with_review("t", "c", _fake_planning_model(), model_config=_FakeModelConfig())
    assert result["backend"] == "autogen-agentchat"
    assert result["autogen_enabled"] is True
    assert result["degraded"] == ""
    assert result["transcript"]


@pytest.mark.asyncio
async def test_autogen_planner_approval_does_not_end_groupchat():
    """规划者输出里带 APPROVED 不能终止群聊——只有审查者的发言能。

    这是探针在集群里跑出来的真实缺陷：终止条件不限定来源时，规划者的模板化
    正文（"……APPROVED"）会在第一条消息后就结束 RoundRobin 群聊，结果是
    rounds=0、审查意见为空、accepted=False，看起来像"方案没通过审查"，
    实际是审查者根本没被叫到。既有用例都把 _plan_with_autogen 打桩，
    所以没暴露。
    """
    autogen_ext_replay = pytest.importorskip("autogen_ext.models.replay")
    from autogen_core.models import CreateResult, RequestUsage

    from app.pro import extensions

    def reply(text: str) -> object:
        return CreateResult(
            finish_reason="stop",
            content=text,
            usage=RequestUsage(prompt_tokens=8, completion_tokens=8),
            cached=False,
        )

    client = autogen_ext_replay.ReplayChatCompletionClient(
        [
            # 规划者的正文里带 APPROVED——这正是触发缺陷的输入
            reply("阶段一：确认输入\n阶段二：执行\n阶段三：归档\nAPPROVED"),
            # 审查者给出通过结论
            reply("审查结论：结构与完整性满足要求，无阻塞问题。APPROVED"),
        ]
    )
    result = await extensions._plan_with_autogen(
        "验证群聊链路",
        "背景",
        _FakeModelConfig(),
        rounds_limit=2,
        budget_chars=2000,
        client_factory=lambda _config: client,
    )
    assert result["backend"] == "autogen-agentchat"
    assert result["rounds"] >= 1, "审查者必须真的发过言"
    assert result["accepted"] is True, "审查者说了 APPROVED 就该判通过"
    assert result["model_calls"] >= 2, "规划者+审查者各至少一次模型调用"
    assert [t["source"] for t in result["transcript"]].count("iacp_reviewer") >= 1


@pytest.mark.asyncio
async def test_autogen_termination_uses_affirmative_review_condition():
    """终止条件不能再用子串匹配 APPROVED。

    TextMentionTermination("APPROVED") 会把 "NOT APPROVED / 暂不 APPROVED"
    也当成通过并提前终止群聊；现在必须走复用 _review_accepted 的自定义条件。
    """
    pytest.importorskip("autogen_agentchat")
    from app.pro import extensions

    termination = extensions._autogen_termination(2)
    parts = list(getattr(termination, "_conditions", (termination,)))
    names = {type(p).__name__ for p in parts}
    assert "_ReviewerApprovedTermination" in names, "终止条件必须按肯定式审查结论判定"
    assert "TextMentionTermination" not in names, "不能退回子串匹配式终止"


@pytest.mark.asyncio
async def test_plan_with_review_disabled_falls_back_builtin(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(extensions, "autogen_available", lambda: True)
    result = await extensions.plan_with_review("t", "c", _fake_planning_model(), model_config=_FakeModelConfig())
    # 未开启开关时绝不调用真实后端：backend 必须如实标注内置实现
    assert result["backend"] == "builtin-debate"
    assert result["autogen_available"] is True


@pytest.mark.asyncio
async def test_plan_with_review_autogen_failure_degrades(monkeypatch):
    from app.pro import extensions

    async def broken(*args, **kwargs):
        raise RuntimeError("autogen boom")

    monkeypatch.setattr(settings, "pro_autogen_enabled", True)
    monkeypatch.setattr(extensions, "autogen_available", lambda: True)
    monkeypatch.setattr(extensions, "_plan_with_autogen", broken)
    result = await extensions.plan_with_review("t", "c", _fake_planning_model(), model_config=_FakeModelConfig())
    assert result["backend"] == "builtin-debate"
    assert "autogen boom" in result["degraded"]


@pytest.mark.asyncio
async def test_generate_document_real_crewai_backend(monkeypatch):
    from app.pro import extensions

    def fake_sync(description, context, model_config, budget_chars):
        return {
            "final": "# 最终文档\n## 概述\n内容",
            "stage_outputs": ["提纲", "正文", "意见", "# 最终文档"],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }

    monkeypatch.setattr(settings, "pro_crewai_enabled", True)
    monkeypatch.setattr(extensions, "crewai_available", lambda: True)
    monkeypatch.setattr(extensions, "_generate_document_with_crewai_sync", fake_sync)
    result = await extensions.generate_document(
        "用户服务", "背景", _fake_document_model(), model_config=_FakeModelConfig()
    )
    assert result["pipeline"] == "crewai"
    assert result["crewai_enabled"] is True
    assert result["degraded"] == ""
    assert len(result["stage_outputs"]) == 4
    assert list(result["files"].values())[0].startswith("# 最终文档")


@pytest.mark.asyncio
async def test_generate_document_disabled_falls_back_builtin(monkeypatch):
    from app.pro import extensions

    monkeypatch.setattr(extensions, "crewai_available", lambda: True)
    result = await extensions.generate_document(
        "用户服务", "背景", _fake_document_model(), model_config=_FakeModelConfig()
    )
    assert result["pipeline"] == "builtin-flow"
    assert result["crewai_available"] is True


@pytest.mark.asyncio
async def test_review_failure_builtin_parses_json():
    from app.pro import extensions

    async def json_model(messages: list[dict]) -> str:
        return '前置说明 {"diagnosis": "缺少空指针检查", "repair_suggestions": ["补充判空"], "needs_retry": true} 后置'

    result = await extensions.review_failure(
        "code_agent", "生成用户服务", "AttributeError: NoneType", {"app.py": "print(1)"}, json_model
    )
    assert result["backend"] == "builtin-review"
    assert result["diagnosis"] == "缺少空指针检查"
    assert result["repair_suggestions"] == ["补充判空"]
    assert result["needs_retry"] is True


@pytest.mark.asyncio
async def test_autogen_model_client_supports_anthropic():
    pytest.importorskip("autogen_ext.models.anthropic")
    from types import SimpleNamespace

    from autogen_ext.models.anthropic import AnthropicChatCompletionClient

    from app.pro.extensions import _autogen_model_client

    config = SimpleNamespace(
        model="claude-sonnet-4-5",
        api_key="sk-test",
        base_url="https://api.anthropic.com/v1",
        api_format="anthropic_messages",
    )
    client = _autogen_model_client(config)
    try:
        assert isinstance(client, AnthropicChatCompletionClient)
        # SDK 会自己拼 /v1/messages，base_url 的尾部 /v1 必须去掉
        assert str(client._client.base_url).rstrip("/") == "https://api.anthropic.com"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_review_failure_plain_text_fallback():
    from app.pro import extensions

    async def plain_model(messages: list[dict]) -> str:
        return "这不是 JSON，是纯文本诊断"

    result = await extensions.review_failure("code_agent", "生成服务", "SyntaxError", None, plain_model)
    assert result["backend"] == "builtin-review"
    assert "纯文本诊断" in result["diagnosis"]
    assert result["needs_retry"] is True


@pytest.mark.asyncio
async def test_judge_plan_acceptance_parses_quality_json():
    """统一审查者 v4：按质量维度输出 JSON，判定器解析 accepted/blockers。"""

    async def json_judge(messages: list[dict]) -> str:
        return (
            '{"accepted": true, "blockers": [], "dimensions": '
            '{"data_consistency": true, "idempotency": true, '
            '"failure_handling": true, "observability": true}}'
        )

    verdict = await experiments.judge_plan_acceptance("t", "第1阶段：a\n第2阶段：b", json_judge)
    assert verdict["accepted"] is True
    assert verdict["judge_version"] == "plan-acceptance-v5"
    assert verdict["dimensions"]["data_consistency"] is True

    async def json_reject(messages: list[dict]) -> str:
        return '{"accepted": false, "blockers": ["缺幂等"], "dimensions": {"idempotency": false}}'

    verdict2 = await experiments.judge_plan_acceptance("t", "方案", json_reject)
    assert verdict2["accepted"] is False
    assert "缺幂等" in verdict2["blockers"]


@pytest.mark.asyncio
async def test_judge_plan_acceptance_falls_back_to_text():
    """模型未按 JSON 输出时回退到文本判定，保持健壮。"""

    async def text_judge(messages: list[dict]) -> str:
        return "结论：APPROVED"

    verdict = await experiments.judge_plan_acceptance("t", "方案", text_judge)
    assert verdict["accepted"] is True
    assert verdict["judge_version"] == "plan-acceptance-v5"


@pytest.mark.asyncio
async def test_repair_rounds_reach_limit(tmp_path: Path):
    """统一审查者永拒绝时，extension_repair 多轮修复跑满上限且记录轮数。"""

    async def always_reject(messages: list[dict]) -> str:
        content = str(messages[-1].get("content") or "")
        if "请严格按四个质量维度" in content:
            return (
                '{"accepted": true, "diagnosis": "", "repair_suggestions": [], '
                '"dimensions": {"data_consistency": true, "idempotency": true, '
                '"failure_handling": true, "observability": true}}'
            )
        if "请给出结论" in content:
            return '{"accepted": false, "blockers": ["缺幂等"], "dimensions": {}}'
        return "第1阶段：存储\n第2阶段：限流"

    await experiments.run_planning_experiment(
        always_reject,
        tmp_path,
        tasks=[{"task_id": "t1", "topic": "x", "context": "y"}],
        max_rounds=1,
        with_repair=True,
    )
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*-extension_repair.json")]
    rec = recs[0]
    assert rec["repaired"] is True
    assert rec["repair_rounds"] == settings.pro_repair_max_rounds
    assert rec["accepted"] is False


@pytest.mark.asyncio
async def test_judge_sees_tail_of_long_plan():
    """v5：超过 8000 字符的长方案，评审者仍能看到结尾章节（回归 v4 截断）。"""
    captured: dict[str, str] = {}

    async def call(messages: list[dict]) -> str:
        captured["content"] = str(messages[-1].get("content") or "")
        return '{"accepted": true, "blockers": [], ' '"dimensions": {"failure_handling": true, "observability": true}}'

    plan = "A" * 9000 + "\n## 第五章 告警阈值\nTAIL-OBSERVABILITY"
    verdict = await experiments.judge_plan_acceptance("t", plan, call)
    assert verdict["accepted"] is True
    assert "TAIL-OBSERVABILITY" in captured["content"]
    assert "全文" in captured["content"]


@pytest.mark.asyncio
async def test_repair_prompt_sees_tail_of_long_plan():
    """v5：修订提示词不再把长方案截到 12000 字符，结尾缺口仍可见。"""
    captured: dict[str, str] = {}

    async def call(messages: list[dict]) -> str:
        captured["content"] = str(messages[-1].get("content") or "")
        return "修订后的方案"

    plan = "A" * 9000 + "\nTAIL-REPAIR"
    out = await experiments.repair_plan_once("t", "ctx", plan, "review", call)
    assert out == "修订后的方案"
    assert "TAIL-REPAIR" in captured["content"]


def test_prompt_text_marks_omission_and_keeps_tail():
    text = "H" * 100 + "M" * 100 + "T" * 100
    clipped = experiments._prompt_text(text, 60)
    assert clipped.startswith("H")
    assert clipped.endswith("T")
    assert "中间省略" in clipped


# ─── 技能消融臂：`baseline_rubric_skill` ─────────────────────────────


def _skill_seed(tmp_path: Path, extra: tuple[tuple[str, str], ...] = ()) -> Path:
    """最小技能快照（`seeds/skills-seed.json`）：技能源只有这一个文件。

    plan-writing 是 plan_agent 的核心技能，karpathy-guidelines 只给 code_agent，
    brainstorming / writing-plans 给 plan_agent。`config` 留空即回退代码里的默认映射。
    """
    items = [
        ("plan-writing", "# 分阶段方案\n每阶段写目标、关键机制与验收口径。"),
        ("brainstorming", "# 头脑风暴\n先列约束，再列方案。"),
        ("writing-plans", "# 写计划\n每阶段给出验收口径。"),
        ("karpathy-guidelines", "# 编码准则\n小步提交，先测后用。"),
        *extra,
    ]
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
            for name, body in items
        ],
    }
    path = tmp_path / "skills-seed.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_build_skill_block_uses_core_skills_and_reports_meta(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    block, meta = experiments.build_skill_block("设计哈希短链服务", "plan_agent")
    assert block.strip(), "技能源存在时应生成非空技能块"
    assert "验收口径" in block, "核心技能内容应被真正注入"
    # 交互式技能不再作为 plan_agent 的核心技能默认注入（见 CORE_SKILLS 修正）
    assert meta["agent_type"] == "plan_agent"
    # karpathy-guidelines 在 DEFAULT_AGENT_TYPES 里只给 code_agent，plan 侧应被过滤掉
    assert meta["skills_available"] == 3
    assert meta["core_skills"] == ["plan-writing"]
    assert meta["chars"] == len(block)
    assert "degraded" not in meta


def test_build_skill_block_degrades_without_shelling_out(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments, "SKILLS_SEED", tmp_path / "missing.json")
    block, meta = experiments.build_skill_block("设计哈希短链服务", "plan_agent")
    assert block == ""
    assert meta["skills_available"] == 0
    assert "degraded" in meta, "缺技能源必须显式降级，不能静默当成'技能无效'"


def test_load_skill_sources_respects_agent_type_filter(tmp_path, monkeypatch):
    # `DEFAULT_AGENT_TYPES` 里 karpathy-guidelines 只允许 code_agent
    seed = _skill_seed(tmp_path)
    monkeypatch.setattr(experiments, "SKILLS_SEED", seed)
    plan_names = {s["name"] for s in experiments.load_skill_sources("plan_agent")}
    code_names = {s["name"] for s in experiments.load_skill_sources("code_agent")}
    assert "karpathy-guidelines" in code_names
    assert "karpathy-guidelines" not in plan_names
    assert "brainstorming" in plan_names
    assert "brainstorming" in code_names

    # 未登记在 DEFAULT_AGENT_TYPES 的技能按"全局可用"处理（生产口径如此）
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path, (("tdd", "# TDD\n先写失败测试。"),)))
    assert "tdd" in {s["name"] for s in experiments.load_skill_sources("plan_agent")}


def test_load_skill_sources_tolerates_broken_entries(tmp_path, monkeypatch):
    seed = _skill_seed(
        tmp_path,
        (
            ("no-content", ""),  # 空正文：没有可注入的内容，跳过
            ("plain-body", "# 直接给正文，不依赖任何 frontmatter"),
        ),
    )
    monkeypatch.setattr(experiments, "SKILLS_SEED", seed)
    skills = experiments.load_skill_sources("plan_agent")
    names = {s["name"] for s in skills}
    assert "brainstorming" in names
    assert "plain-body" in names, "快照里没有 frontmatter 概念，正文即内容"
    assert "no-content" not in names
    assert all(s["content"] for s in skills)


@pytest.mark.asyncio
async def test_rubric_skill_arm_only_differs_by_skill_block(tmp_path, monkeypatch):
    """技能臂 = 技能块 + 与对照臂逐字相同的 rubric 提示词。

    只比"你是任务规划者。"之后的部分：技能块是前置的，尾部必须完全同源，
    否则增量里会混进提示词措辞差异。
    """
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    seen: dict[str, list[str]] = {"rubric": [], "skill": []}

    def make(bucket: str):
        async def call(messages: list[dict]) -> str:
            seen[bucket].append(str(messages[0]["content"]))
            return "第1阶段：存储选型\n第2阶段：限流\n第3阶段：演练"

        return call

    await experiments.baseline_plan_with_rubric("设计哈希短链服务", "背景", make("rubric"), budget_chars=2000)
    out = await experiments.baseline_plan_with_rubric_skill(
        "设计哈希短链服务", "背景", make("skill"), budget_chars=2000
    )
    assert out["backend"] == "baseline-rubric-skill-single-call"
    assert out["model_calls"] == 1
    assert out["skill_block_chars"] > 0
    assert out["skills"]["core_skills"] == ["plan-writing"]

    marker = "你是任务规划者。"
    tails = {prompt[prompt.index(marker) :] for prompt in seen["skill"]}
    assert tails, "技能臂应真的把提示词发给模型"
    assert tails <= {prompt[prompt.index(marker) :] for prompt in seen["rubric"]}
    assert seen["skill"][0].startswith(experiments.build_skill_block("设计哈希短链服务")[0])


def test_build_skill_block_only_filters_to_named_skill(tmp_path, monkeypatch):
    """技能对齐消融：`only` 只保留指定技能，元信息照实记录过滤结果。"""
    monkeypatch.setattr(experiments, "SKILLS_SEED", _skill_seed(tmp_path))
    block, meta = experiments.build_skill_block("设计哈希短链服务", only=("writing-plans",))
    assert "写计划" in block
    assert "头脑风暴" not in block, "未指定的技能必须真的被摘掉"
    assert meta["skill_only"] == ["writing-plans"]
    assert meta["skills_available"] == 1
    # 不存在的技能名要显式降级，不能悄悄变成空块当"技能无效"
    empty, meta2 = experiments.build_skill_block("设计哈希短链服务", only=("nope",))
    assert empty == ""
    assert "degraded" in meta2


def _fake_db_session(rows: list[object]):
    """构造最小的 async session 替身：只实现 execute().scalars().all() 与上下文协议。"""

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return rows

    class _Session:
        async def execute(self, _stmt):
            return _Result()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    return _Session()


def test_load_skill_sources_db_reads_skill_configs(monkeypatch):
    """`source="db"` 必须读表（线上那一版），而不是回落到目录。"""
    from app.core.skill_loader import SkillConfig

    row = SkillConfig(
        name="plan-writing",
        content="方案写作契约正文",
        enabled=True,
        config={"core_for": ["plan_agent"]},
    )
    monkeypatch.setattr("app.db.async_session", lambda: _fake_db_session([row]))
    monkeypatch.setattr("app.db.engine", _FakeEngine())

    skills = experiments.load_skill_sources("plan_agent", source="db")
    assert [s["name"] for s in skills] == ["plan-writing"]
    assert skills[0]["content"] == "方案写作契约正文"


class _FakeEngine:
    """只提供一个可 await 的 dispose：测试不连真库，也不需要清理连接池。"""

    async def dispose(self):
        return None
