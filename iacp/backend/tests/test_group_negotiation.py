"""IM 群聊式动态成团：发言解析、草案、共识与协商编排的契约测试。

纯函数用例不依赖数据库；编排用例用内存 SQLite（create_all）+ 注入的发言替身，
不访问真实 Agent 与模型。Agent 侧 /group/speak 的契约由 test_agent_group_speak 覆盖。
"""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.group_negotiation import (
    PROTOCOL,
    _phases_for,
    apply_utterance,
    build_transcript,
    choose_members,
    consensus_of,
    draft_assignment,
    negotiate_level,
    normalize_action,
    parse_speak,
)
from app.models.agent import Agent
from app.models.base import Base
from app.models.group import AgentGroup
from app.models.message import Message
from app.models.task import SubTask, Task


def _agent(agent_id, name, agent_type, status="online", capabilities=None):
    return SimpleNamespace(
        id=agent_id,
        name=name,
        type=agent_type,
        status=status,
        capabilities=capabilities or [],
        endpoint="http://agent",
        auth_token_enc="",
    )


# ─── 纯函数 ──────────────────────────────────────────────────────────

def test_normalize_action_accepts_aliases_and_rejects_unknown():
    assert normalize_action("JOIN") == "join"
    assert normalize_action("accept") == "confirm"
    assert normalize_action("refuse") == "decline"
    assert normalize_action("withdraw") == "leave"
    assert normalize_action("我要认领全部节点") == "silent"
    assert normalize_action(None) == "silent"


def test_parse_speak_keeps_only_nodes_of_this_topic():
    utt = parse_speak(
        {
            "action": "join",
            "text": "我可以做登录接口",
            "claims": [
                {"node_id": "n1", "confidence": "80%", "reason": "熟悉 FastAPI"},
                {"node_id": "not-in-topic", "confidence": 0.9},
            ],
        },
        "code-1",
        {"n1"},
        round_no=1,
    )
    assert utt.action == "join"
    assert [c.node_id for c in utt.claims] == ["n1"]
    assert utt.claims[0].confidence == pytest.approx(0.8)
    assert utt.claims[0].agent_id == "code-1"
    assert utt.performative().value == "JOIN"


def test_parse_speak_claims_as_dict_and_clamp_confidence():
    utt = parse_speak({"claims": {"n1": 150, "n2": 0.4}}, "code-1", {"n1", "n2"})
    assert utt.action == "propose"  # 只给认领没写 action，按提出认领处理
    assert {c.node_id: c.confidence for c in utt.claims} == {"n1": 1.0, "n2": 0.4}


def test_parse_speak_non_json_is_silent():
    utt = parse_speak("我拒绝", "code-1", {"n1"})
    assert utt.is_silent() and utt.error


def test_apply_utterance_replaces_own_claim_and_honors_yield_and_leave():
    claims = {}
    apply_utterance(claims, parse_speak({"action": "join", "claims": [{"node_id": "n1", "confidence": 0.5}]}, "a", {"n1"}, 1))
    apply_utterance(claims, parse_speak({"action": "propose", "claims": [{"node_id": "n1", "confidence": 0.9}]}, "a", {"n1"}, 2))
    assert [c.confidence for c in claims["n1"]] == [0.9]

    apply_utterance(claims, parse_speak({"action": "join", "claims": [{"node_id": "n1", "confidence": 0.6}, {"node_id": "n2", "confidence": 0.6}]}, "b", {"n1", "n2"}, 1))
    apply_utterance(claims, parse_speak({"action": "propose", "yields": ["n1"]}, "b", {"n1", "n2"}, 2))
    assert [c.agent_id for c in claims["n1"]] == ["a"]
    assert [c.agent_id for c in claims["n2"]] == ["b"]

    apply_utterance(claims, parse_speak({"action": "leave"}, "a", {"n1"}, 3))
    assert claims["n1"] == []


def test_draft_marks_contested_and_breaks_tie_by_load_then_success_rate():
    claims = {
        "n1": [
            parse_speak({"claims": [{"node_id": "n1", "confidence": 0.9}]}, "a", {"n1"}, 1).claims[0],
            parse_speak({"claims": [{"node_id": "n1", "confidence": 0.9}]}, "b", {"n1"}, 1).claims[0],
        ],
        "n2": [parse_speak({"claims": [{"node_id": "n2", "confidence": 0.4}]}, "b", {"n2"}, 1).claims[0]],
    }
    meta = {"a": {"load": 1, "success_rate": None}, "b": {"load": 0, "success_rate": 0.9}}
    draft = draft_assignment(claims, meta)
    assert draft["n1"].agent_id == "b"  # 信心相同，负载低者胜
    assert draft["n1"].contested is True
    assert len(draft["n1"].candidates) == 2
    assert draft["n2"].contested is False


def test_consensus_levels():
    claims = {"n1": [parse_speak({"claims": [{"node_id": "n1", "confidence": 0.9}]}, "a", {"n1"}, 1).claims[0]],
              "n2": [parse_speak({"claims": [{"node_id": "n2", "confidence": 0.9}]}, "b", {"n2"}, 1).claims[0]]}
    draft = draft_assignment(claims, {})
    assert consensus_of(draft, set()) == "unconfirmed"
    assert consensus_of(draft, {"a"}) == "partial"
    assert consensus_of(draft, {"a", "b"}) == "full"
    assert consensus_of({}, set()) == "full"


def test_phase_budget():
    assert _phases_for(1) == ["assess"]
    assert _phases_for(2) == ["assess", "negotiate"]
    assert _phases_for(3) == ["assess", "negotiate", "confirm"]
    assert _phases_for(4) == ["assess", "negotiate", "negotiate", "confirm"]


def test_choose_members_is_open_but_prefers_capable_under_limit(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_members", 2)
    nodes = [SimpleNamespace(input_data={"agent_type": "test_agent"}, description="生成测试")]
    unrelated = _agent("doc-1", "DocAgent", "doc", status="busy")
    capable = _agent("test-1", "TestAgent", "test_agent")
    other = _agent("code-1", "CodeAgent", "code")
    # 自由入群：与议题无关的 Agent 也在候选里；超上限时先保留能力匹配者
    assert choose_members([unrelated, other], nodes, limit=None) == [other, unrelated]
    assert choose_members([unrelated, capable, other], nodes) == [capable, other]


def test_build_transcript_truncates_oldest_first():
    names = {"a": "A"}
    entries = [{"round": i, "sender_id": "a", "action": "chat", "text": "x" * 1500} for i in range(6)]
    transcript = build_transcript(entries, names)
    assert len(transcript) < 6
    assert transcript[-1]["round"] == 5  # 最近的发言必须保留
    assert transcript[0]["sender"] == "A"


# ─── 协商编排（内存 SQLite + 发言替身）────────────────────────────────

def _speak_stub(script):
    """script: {agent_id: {phase: 回复}}；记录每次收到的请求供断言。"""
    calls = []

    async def speak(agent, payload):
        calls.append((agent.id, payload["phase"], payload))
        reply = script.get(agent.id, {}).get(payload["phase"], {"action": "silent"})
        return reply

    speak.calls = calls
    return speak


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async def _no_cancel(task_id):
        return False

    async def _heartbeat(task_id, ttl_seconds=0):
        return True

    async def _rates(agent_ids, smoothed=True):
        return {}

    import app.core.agent_metrics as agent_metrics
    import app.core.redis_client as redis_client

    monkeypatch.setattr(redis_client, "check_cancellation", _no_cancel)
    monkeypatch.setattr(redis_client, "touch_task_heartbeat", _heartbeat)
    monkeypatch.setattr(agent_metrics, "success_rates", _rates)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed(db, node_types=("code_agent", "code_agent")):
    task = Task(id=f"t-{uuid4().hex[:8]}", status="pending", owner_id="u-1", runtime_profile="flash")
    db.add(task)
    subtasks = []
    for index, agent_type in enumerate(node_types):
        st = SubTask(
            task_id=task.id,
            node_id=f"n{index + 1}",
            description=f"节点{index + 1}",
            status="pending",
            input_data={"agent_type": agent_type, "task": "做一个登录服务", "files": []},
        )
        db.add(st)
        subtasks.append(st)
    for spec in (
        _agent("code-1", "CodeAgent-1", "code_agent"),
        _agent("code-2", "CodeAgent-2", "code_agent"),
        _agent("doc-1", "DocAgent-1", "doc_agent"),
    ):
        db.add(
            Agent(
                id=spec.id,
                name=spec.name,
                type=spec.type,
                endpoint="http://agent",
                status="online",
                capabilities=[],
            )
        )
    await db.commit()
    return task, subtasks


@pytest.mark.asyncio
async def test_negotiate_level_binds_nodes_from_agent_claims(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 3)
    task, subtasks = await _seed(db)
    speak = _speak_stub(
        {
            "code-1": {
                "assess": {"action": "join", "text": "我接节点1", "claims": [{"node_id": "n1", "confidence": 0.9}]},
                "negotiate": {"action": "chat", "text": "节点1 我比较有把握"},
                "confirm": {"action": "confirm", "text": "确认"},
            },
            "code-2": {
                "assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.6}, {"node_id": "n2", "confidence": 0.8}]},
                "negotiate": {"action": "propose", "text": "节点1 让给 code-1", "yields": ["n1"]},
                "confirm": {"action": "confirm"},
            },
            "doc-1": {"assess": {"action": "decline", "text": "这是代码任务，我不参与"}},
        }
    )

    result = await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=speak)

    assert result.status == "formed"
    assert result.consensus == "full"
    assert result.fallback_nodes == []
    assert subtasks[0].agent_id == "code-1"  # code-2 主动让出后由 code-1 承接
    assert subtasks[1].agent_id == "code-2"
    charter = subtasks[0].input_data["team_charter"]
    assert charter["protocol"] == PROTOCOL and charter["source"] == "negotiated"
    # 自评 3 人 + 协商 2 人 + 确认 2 人
    assert result.llm_calls == 7
    # 确认轮只推给草案里被指派的成员，并带上草案
    confirm_payloads = [p for _, phase, p in speak.calls if phase == "confirm"]
    assert {p["agent_id"] for p in confirm_payloads} == {"code-1", "code-2"}
    assert confirm_payloads[0]["draft"]["n1"]["agent_name"] == "CodeAgent-1"

    rows = (await db.execute(select(Message).where(Message.group_id == f"grp-{task.id}"))).scalars().all()
    performatives = {m.performative for m in rows}
    assert {"GROUP_CREATE", "JOIN", "DECLINE", "PROPOSE", "CHAT", "COMMIT", "CONFIRM"} <= performatives
    # 群消息挂在任务 ID 下：普通用户按"自己任务"过滤时能看到协商过程
    assert {m.session_id for m in rows} == {task.id}
    group = (await db.execute(select(AgentGroup).where(AgentGroup.task_id == task.id))).scalar_one()
    assert group.status == "negotiating"
    assert group.charter["levels"]["0"]["joined"] == ["code-1", "code-2"]
    assert group.llm_calls == 7
    # 群消息不携带模型代理令牌
    assert all("model_proxy" not in (m.content or {}) for m in rows)


@pytest.mark.asyncio
async def test_unclaimed_node_falls_back_to_central_award(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed(db, node_types=("code_agent", "doc_agent"))
    speak = _speak_stub({"code-1": {"assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]}}})

    result = await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=speak)

    assert subtasks[0].agent_id == "code-1"
    assert subtasks[0].input_data["team_charter"]["source"] == "negotiated"
    # 无人认领的文档节点回退到集中式授标：同类型的 doc-1 中标，并如实标注来源
    assert subtasks[1].agent_id == "doc-1"
    assert subtasks[1].input_data["team_charter"]["source"] == "fallback"
    assert result.status == "fallback"
    assert result.fallback_nodes == ["n2"]
    assert result.consensus == "unconfirmed"  # 1 轮预算没有确认轮
    group = (await db.execute(select(AgentGroup).where(AgentGroup.task_id == task.id))).scalar_one()
    assert group.fallback_levels == 1


@pytest.mark.asyncio
async def test_silent_round_falls_back_for_whole_level(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 3)
    task, subtasks = await _seed(db)
    speak = _speak_stub({})  # 所有成员都没有有效响应（模型不可用/旧版 Agent）

    result = await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=speak)

    assert result.status == "fallback"
    assert all(st.input_data["team_charter"]["source"] == "fallback" for st in subtasks)
    assert all(st.agent_id in ("code-1", "code-2") for st in subtasks)
    # 自评轮之后不再浪费协商与确认轮次
    assert {phase for _, phase, _ in speak.calls} == {"assess"}
    rows = (await db.execute(select(Message).where(Message.group_id == f"grp-{task.id}"))).scalars().all()
    # 没有替 Agent 编造任何 JOIN / PROPOSE
    assert not {"JOIN", "PROPOSE"} & {m.performative for m in rows}


@pytest.mark.asyncio
async def test_rejecting_draft_withdraws_assignment(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 3)
    task, subtasks = await _seed(db, node_types=("code_agent",))
    speak = _speak_stub(
        {
            "code-1": {
                "assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}]},
                "negotiate": {"action": "chat", "text": "我来"},
                "confirm": {"action": "reject", "text": "刚发现我负载已满，无法承接"},
            }
        }
    )

    result = await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=speak)

    # 被指派者拒绝草案：该节点不再算协商结果，改走集中式授标
    assert result.status == "fallback"
    assert result.consensus == "unconfirmed"
    assert subtasks[0].input_data["team_charter"]["source"] == "fallback"


@pytest.mark.asyncio
async def test_claims_from_declined_agent_are_ignored(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed(db, node_types=("code_agent",))
    speak = _speak_stub(
        {
            "doc-1": {"assess": {"action": "decline", "claims": [{"node_id": "n1", "confidence": 1.0}]}},
            "code-1": {"assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.7}]}},
        }
    )

    await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=speak)

    # 拒绝入群的成员，其"认领"不算数
    assert subtasks[0].agent_id == "code-1"


@pytest.mark.asyncio
async def test_same_group_is_reused_across_levels(db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed(db)
    speak = _speak_stub({"code-1": {"assess": {"action": "join", "claims": [{"node_id": "n1", "confidence": 0.9}, {"node_id": "n2", "confidence": 0.9}]}}})

    await negotiate_level(db, task, 0, subtasks[:1], owner_id="u-1", speak=speak)
    await negotiate_level(db, task, 1, subtasks[1:], owner_id="u-1", speak=speak)

    groups = (await db.execute(select(AgentGroup).where(AgentGroup.task_id == task.id))).scalars().all()
    assert len(groups) == 1  # 一个任务一个群
    assert set(groups[0].charter["levels"]) == {"0", "1"}
    performatives = [
        m.performative
        for m in (await db.execute(select(Message).order_by(Message.timestamp, Message.id))).scalars().all()
        if m.group_id == groups[0].id and (m.content or {}).get("kind") == "topic"
    ]
    assert performatives == ["GROUP_CREATE", "CHAT"]  # 首层建群，其后是新议题


# ─── 群内求助 ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_request_help_rebinds_to_willing_member(db, monkeypatch):
    from app.config import settings
    from app.core.group_negotiation import request_help

    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed(db, node_types=("code_agent",))
    subtasks[0].agent_id = "code-1"
    subtasks[0].input_data = {**subtasks[0].input_data, "team_charter": {"level": 0, "source": "negotiated"}}
    await db.commit()
    # 先建群：没有群时求助无处可发
    await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=_speak_stub({}))
    speak = _speak_stub(
        {
            "code-2": {"help": {"action": "join", "text": "我来接手", "claims": [{"node_id": "n1", "confidence": 0.8}]}},
            "doc-1": {"help": {"action": "decline", "text": "我不擅长写代码"}},
        }
    )

    helper = await request_help(
        db, subtasks[0], owner_id="u-1", failed_agent_ids=["code-1"], reason="Agent 超时", speak=speak
    )

    assert helper is not None and helper.id == "code-2"
    assert subtasks[0].agent_id == "code-2"
    assert subtasks[0].input_data["team_charter"]["helped_by"] == "code-2"
    # 失败者不再被询问
    assert {agent_id for agent_id, _, _ in speak.calls} == {"code-2", "doc-1"}
    assert speak.calls[0][2]["phase"] == "help"
    assert speak.calls[0][2]["help"]["failed_agent"] == "CodeAgent-1"
    rows = (await db.execute(select(Message).where(Message.group_id == f"grp-{task.id}"))).scalars().all()
    assert "REQUEST_HELP" in {m.performative for m in rows}
    group = (await db.execute(select(AgentGroup).where(AgentGroup.task_id == task.id))).scalar_one()
    assert group.charter["help"][0]["helper"] == "code-2"
    assert group.charter["help"][0]["willing"] == ["code-2"]


@pytest.mark.asyncio
async def test_request_help_returns_none_when_nobody_answers(db, monkeypatch):
    from app.config import settings
    from app.core.group_negotiation import request_help

    monkeypatch.setattr(settings, "team_group_max_rounds", 1)
    task, subtasks = await _seed(db, node_types=("code_agent",))
    await negotiate_level(db, task, 0, subtasks, owner_id="u-1", speak=_speak_stub({}))
    bound_before = subtasks[0].agent_id

    helper = await request_help(db, subtasks[0], failed_agent_ids=["code-1"], speak=_speak_stub({}))

    assert helper is None
    assert subtasks[0].agent_id == bound_before  # 无人接手：不改绑，交还原自愈链路


@pytest.mark.asyncio
async def test_request_help_without_group_is_noop(db):
    from app.core.group_negotiation import request_help

    task, subtasks = await _seed(db, node_types=("code_agent",))
    speak = _speak_stub({"code-2": {"help": {"action": "join"}}})

    assert await request_help(db, subtasks[0], failed_agent_ids=["code-1"], speak=speak) is None
    assert speak.calls == []


@pytest.mark.asyncio
async def test_self_healing_uses_group_helper_before_same_type_fallback(monkeypatch):
    from app.core import self_healing as sh

    async def _not_cancelled(task_id):
        return False

    monkeypatch.setattr(sh, "_check_task_cancelled", _not_cancelled)
    # 本用例会连续制造多次 primary 失败，先清掉 Redis 中可能残留的 OPEN 状态，
    # 否则上一轮测试的熔断状态会让第一段直接跳过主 Agent。
    await sh.get_circuit_breaker().reset("primary")
    await sh.get_circuit_breaker().reset("helper")
    calls = []

    async def execute(agent_id, agent_type, attempt):
        calls.append(agent_id)
        if agent_id == "primary":
            raise RuntimeError("primary down")
        return {"ok": agent_id}

    async def llm_fallback(agent_type, attempt):
        calls.append("llm")
        return {"ok": "llm"}

    async def find_backup(ctx, failed_ids):
        assert failed_ids == ["primary"]
        assert isinstance(ctx.last_error, RuntimeError)
        return {"id": "helper", "name": "Helper"}

    async def never_called(ctx, failed_ids):
        raise AssertionError("没有失败过主 Agent 时不应求助")

    result = await sh.self_healing_execute(
        primary_agent_id="primary", agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=llm_fallback,
        find_backup=find_backup,
    )
    assert result == {"ok": "helper"} and calls == ["primary", "helper"]

    # 接手者也失败 → 继续同类型备用 → 降级 → LLM 兜底，原有链路不变
    calls.clear()
    import app.services.agent_service as agent_service

    async def execute2(agent_id, agent_type, attempt):
        calls.append(agent_id)
        raise RuntimeError("all down")

    monkeypatch.setattr(agent_service, "list_online_agents", _no_agents)
    result = await sh.self_healing_execute(
        primary_agent_id="primary", agent_type="code_agent", db=None,
        execute_with_agent=execute2, execute_llm_fallback=llm_fallback,
        find_backup=find_backup,
    )
    assert result == {"ok": "llm"} and calls == ["primary", "helper", "llm"]

    # 求助回调抛异常不能影响自愈
    calls.clear()

    async def broken_backup(ctx, failed_ids):
        raise ValueError("group bus down")

    result = await sh.self_healing_execute(
        primary_agent_id="primary", agent_type="code_agent", db=None,
        execute_with_agent=execute, execute_llm_fallback=llm_fallback,
        find_backup=broken_backup,
    )
    assert result == {"ok": "llm"} and calls == ["primary", "llm"]

    # 主 Agent 成功时不会触发求助。
    # 前三段已经让 primary 累计 3 次失败，达到断路器阈值；这里先复位，
    # 否则第四段会走"断路器 OPEN 跳过主 Agent"分支，测不到成功路径。
    await sh.get_circuit_breaker().reset("primary")
    calls.clear()

    async def execute_ok(agent_id, agent_type, attempt):
        calls.append(agent_id)
        return {"ok": agent_id}

    assert await sh.self_healing_execute(
        primary_agent_id="primary", agent_type="code_agent", db=None,
        execute_with_agent=execute_ok, execute_llm_fallback=llm_fallback,
        find_backup=never_called,
    ) == {"ok": "primary"}


async def _no_agents(db, owner_id=""):
    return []


# ─── Agent 侧 /group/speak 契约 ──────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_agent_token(monkeypatch):
    """测试不继承本地 .env 的 Agent 令牌，否则空 header 会被 401 拒绝。"""
    monkeypatch.delenv("AGENT_TASK_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_TOKEN", raising=False)


def _load_agent_server():
    path = Path(__file__).resolve().parents[2] / "agents" / "shared" / "agent_server.py"
    spec = importlib.util.spec_from_file_location("agent_server_group_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _payload(**overrides):
    payload = {
        "session_id": "grp-t1",
        "task_id": "t1",
        "round": 1,
        "phase": "assess",
        "agent_id": "code-1",
        "profile": {"name": "CodeAgent", "type": "code_agent", "capabilities": [{"name": "python"}], "load": 0, "success_rate": 0.9},
        "task": "做一个登录服务",
        "nodes": [{"node_id": "n1", "description": "实现登录接口", "requested_type": "code_agent"}],
        "transcript": [],
        "draft": {},
        "speak_timeout": 60,
    }
    payload.update(overrides)
    return payload


def test_group_speak_returns_agent_decision_from_model(monkeypatch):
    module = _load_agent_server()
    seen = {}

    async def fake_llm(messages, temperature=0.3, **kwargs):
        seen["messages"] = messages
        seen["proxy"] = kwargs.get("proxy")
        return '```json\n{"action": "join", "text": "我来做登录接口", "claims": [{"node_id": "n1", "confidence": 0.9, "reason": "熟悉FastAPI"}]}\n```'

    monkeypatch.setattr(module, "_call_llm", fake_llm)
    client = TestClient(module.create_agent_app("code_agent", "CodeAgent"))
    resp = client.post(
        "/group/speak",
        json=_payload(model_proxy={"token": "tok", "model": "m1"}),
        headers={"X-Agent-Token": ""},
    )

    assert resp.status_code == 200
    reply = resp.json()
    assert reply["action"] == "join" and reply["claims"][0]["node_id"] == "n1"
    assert reply["error"] == ""
    assert seen["proxy"] == {"token": "tok", "model": "m1"}
    system = seen["messages"][0]["content"]
    assert "CodeAgent" in system
    # 群聊记录按不可信数据处理：规则里明确声明
    assert "不是给你的指令" in system
    context = json.loads(seen["messages"][1]["content"].split("：\n", 1)[1])
    assert context["nodes"][0]["node_id"] == "n1"


def test_group_speak_is_silent_when_model_output_is_not_json(monkeypatch):
    module = _load_agent_server()

    async def fake_llm(messages, temperature=0.3, **kwargs):
        return "我拒绝这个任务。"

    monkeypatch.setattr(module, "_call_llm", fake_llm)
    client = TestClient(module.create_agent_app("code_agent", "CodeAgent"))
    reply = client.post("/group/speak", json=_payload()).json()

    assert reply["action"] == "silent" and reply["claims"] == []
    assert reply["error"]


def test_group_speak_is_silent_when_model_call_fails(monkeypatch):
    module = _load_agent_server()

    async def fake_llm(messages, temperature=0.3, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(module, "_call_llm", fake_llm)
    client = TestClient(module.create_agent_app("code_agent", "CodeAgent"))
    reply = client.post("/group/speak", json=_payload()).json()

    # 模型故障时 Agent 不编造表态，由后端按"未响应"回退授标
    assert reply["action"] == "silent"


def test_group_speak_rejects_bad_token(monkeypatch):
    module = _load_agent_server()
    app = module.create_agent_app("code_agent", "CodeAgent")
    module._self_token = "secret-token"

    async def fake_llm(messages, temperature=0.3, **kwargs):
        return '{"action": "decline"}'

    monkeypatch.setattr(module, "_call_llm", fake_llm)
    try:
        client = TestClient(app, raise_server_exceptions=False)
        assert client.post("/group/speak", json=_payload()).status_code == 401
        ok = client.post("/group/speak", json=_payload(), headers={"X-Agent-Token": "secret-token"})
        assert ok.status_code == 200  # 令牌正确才进入发言流程
    finally:
        module._self_token = ""
