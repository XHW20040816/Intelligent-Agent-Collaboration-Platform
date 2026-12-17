"""集中式能力市场组队的纯函数与信封契约测试。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.ioa_protocol import validate_envelope
from app.core.team_formation import (
    TEAM_MODE_CENTRAL,
    TEAM_MODE_IOA,
    build_team_messages,
    form_team,
    normalize_agent_type,
    normalize_team_mode,
    persist_team_messages,
    resolve_team_mode,
    team_mode_of_subtask,
    team_mode_of_task,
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


# ─── 分工模式：合同网主线 vs IoA 对照实验组 ───────────────────────────


def test_normalize_team_mode_defaults_to_central_and_maps_aliases():
    assert normalize_team_mode(None) == TEAM_MODE_CENTRAL
    assert normalize_team_mode("") == TEAM_MODE_CENTRAL
    assert normalize_team_mode("central") == TEAM_MODE_CENTRAL
    assert normalize_team_mode("capability") == TEAM_MODE_CENTRAL
    assert normalize_team_mode("im_group") == TEAM_MODE_IOA
    assert normalize_team_mode("IM-GROUP") == TEAM_MODE_IOA
    assert normalize_team_mode("ioa") == TEAM_MODE_IOA
    assert normalize_team_mode("free_negotiation") == TEAM_MODE_IOA


def test_resolve_team_mode_keeps_contract_net_as_default():
    assert resolve_team_mode(None) == TEAM_MODE_CENTRAL
    assert resolve_team_mode("central") == TEAM_MODE_CENTRAL


def test_resolve_team_mode_requires_experiment_switch_for_ioa():
    with pytest.raises(ValueError, match="对照实验"):
        resolve_team_mode("im_group")

    assert (
        resolve_team_mode("im_group", experiment_enabled=True) == TEAM_MODE_IOA
    )
    # 旧的实验部署方式（全局 default=im_group）仍然可用
    assert (
        resolve_team_mode("im_group", default="im_group") == TEAM_MODE_IOA
    )


def test_team_mode_of_task_reads_frozen_mode_with_legacy_fallbacks():
    frozen = SimpleNamespace(
        dag_definition={"team": {"mode": "im_group", "market": "capability"}}
    )
    legacy_ioa = SimpleNamespace(
        dag_definition={"team": {"protocol": "ioa-im-group-v1"}}
    )
    legacy_central = SimpleNamespace(dag_definition={"team": {"market": "capability"}})
    missing = SimpleNamespace(dag_definition={"nodes": []})

    assert team_mode_of_task(frozen) == TEAM_MODE_IOA
    assert team_mode_of_task(legacy_ioa) == TEAM_MODE_IOA
    assert team_mode_of_task(legacy_central) == TEAM_MODE_CENTRAL
    assert team_mode_of_task(missing) == TEAM_MODE_CENTRAL


def test_team_mode_of_subtask_reads_frozen_value():
    assert (
        team_mode_of_subtask(SimpleNamespace(input_data={"team_mode": "im_group"}))
        == TEAM_MODE_IOA
    )
    assert (
        team_mode_of_subtask(SimpleNamespace(input_data={"team_mode": "central"}))
        == TEAM_MODE_CENTRAL
    )
    assert team_mode_of_subtask(SimpleNamespace(input_data={})) is None
    assert team_mode_of_subtask(SimpleNamespace(input_data=None)) is None
