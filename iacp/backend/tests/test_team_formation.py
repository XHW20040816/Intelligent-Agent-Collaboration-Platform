"""集中式能力市场组队的纯函数与信封契约测试。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.core.ioa_protocol import validate_envelope
from app.core.team_formation import (
    build_team_messages,
    form_team,
    normalize_agent_type,
    persist_team_messages,
)
from app.models.message import Message


def _agent(agent_id, name, agent_type, status="online", age=5, capabilities=None):
    return SimpleNamespace(
        id=agent_id,
        name=name,
        type=agent_type,
        status=status,
        capabilities=capabilities or [],
        last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=age),
    )


def _node(node_id="1", agent_type="code_agent", description="实现登录接口"):
    return SimpleNamespace(node_id=node_id, agent_type=agent_type, description=description)


def test_normalize_agent_type_keeps_plan_alias():
    assert normalize_agent_type("code_agent") == "code"
    assert normalize_agent_type("Review-Agent") == "review"
    assert normalize_agent_type("plan_agent") == "plan"
    assert normalize_agent_type(None) == "code"


def test_exact_type_beats_capability_agent_at_equal_semantic():
    code = _agent("code-1", "CodeAgent", "code")
    doc = _agent("doc-1", "DocAgent", "doc", capabilities=["code"])
    node = _node()

    awards = form_team([node], [code, doc], {"1": {"code-1": 0.6, "doc-1": 0.6}})

    assert awards[0].selected_agent_id == "code-1"
    assert awards[0].bids[0].type_match == 1.0
    assert awards[0].bids[1].capability_match == 0.8


def test_capability_agent_wins_when_primary_overloaded_and_stale():
    code = _agent("code-1", "CodeAgent", "code", status="busy", age=600)
    doc = _agent("doc-1", "DocAgent", "doc", capabilities=["code"])
    node = _node()

    awards = form_team([node], [code, doc], {"1": {"code-1": 0.5, "doc-1": 0.5}})

    assert awards[0].selected_agent_id == "doc-1"
    assert awards[0].selected_agent_type == "doc"
    assert "跨类型" in awards[0].rationale


def test_idle_peer_beats_busy_peer_of_same_type():
    busy = _agent("a", "A", "code", status="busy")
    idle = _agent("b", "B", "code")

    awards = form_team([_node()], [busy, idle], {"1": {"a": 0.6, "b": 0.6}})

    assert awards[0].selected_agent_id == "b"


def test_no_matching_capability_leaves_node_unbound():
    code = _agent("code-1", "CodeAgent", "code")
    node = _node(agent_type="test_agent", description="生成测试用例")

    awards = form_team([node], [code], {"1": {"code-1": 0.9}})

    assert awards[0].selected_agent_id is None
    assert "未绑定" in awards[0].rationale


def test_capability_dict_tags_are_matched():
    doc = _agent(
        "doc-1",
        "DocAgent",
        "doc",
        capabilities=[{"name": "文档", "tags": ["test", "qa"]}],
    )
    node = _node(agent_type="test_agent", description="补齐测试")

    awards = form_team([node], [doc], {"1": {"doc-1": 0.2}})

    assert awards[0].selected_agent_id == "doc-1"
    assert awards[0].bids[0].capability_match == 0.8


def test_team_messages_cover_cfp_propose_accept_and_reject():
    code = _agent("code-1", "CodeAgent", "code")
    doc = _agent("doc-1", "DocAgent", "doc", capabilities=["code"])
    awards = form_team([_node()], [code, doc], {"1": {"code-1": 0.6, "doc-1": 0.6}})

    messages = build_team_messages("task-1", awards)
    performatives = {m["performative"] for m in messages}

    assert {
        "CALL_FOR_PROPOSALS",
        "PROPOSE",
        "ACCEPT_PROPOSAL",
        "REJECT_PROPOSAL",
    } <= performatives
    assert all(m["session_id"] == "team-task-1" for m in messages)
    for envelope in messages:
        validate_envelope(envelope)


def test_persist_team_messages_writes_auditable_rows():
    class _FakeDb:
        def __init__(self):
            self.rows = []

        def add(self, row):
            self.rows.append(row)

    code = _agent("code-1", "CodeAgent", "code")
    awards = form_team([_node()], [code], {"1": {"code-1": 0.6}})
    db = _FakeDb()

    count = persist_team_messages(db, "task-9", awards)

    assert count == 3  # CfP + PROPOSE + ACCEPT
    assert len(db.rows) == count
    assert all(isinstance(row, Message) for row in db.rows)
    assert {row.performative for row in db.rows} == {
        "CALL_FOR_PROPOSALS",
        "PROPOSE",
        "ACCEPT_PROPOSAL",
    }
    assert all(row.session_id == "team-task-9" for row in db.rows)
