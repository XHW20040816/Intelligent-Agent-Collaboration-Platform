# -*- coding: utf-8 -*-
"""编排准入影子记录的用例：只验证"记录什么"，不验证"拦什么"（本版不拦）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.pro import gate


def _task(dag: dict | None = None, task_id: str = "task-1") -> SimpleNamespace:
    return SimpleNamespace(id=task_id, dag_definition=dag)


@pytest.fixture
def loguru_sink():
    """loguru 不走 stdlib logging，capsys 抓不到；临时挂一个内存 sink。"""
    from loguru import logger as _logger

    messages: list[str] = []
    handler_id = _logger.add(lambda message: messages.append(str(message)), format="{message}")
    yield messages
    _logger.remove(handler_id)


def _dag(*agent_types: str) -> dict:
    return {"nodes": [{"node_id": str(i), "agent_type": t} for i, t in enumerate(agent_types, 1)], "edges": []}


def test_gate_mode_defaults_to_off(monkeypatch):
    monkeypatch.delenv("ORCH_GATE_MODE", raising=False)
    assert gate.gate_mode() == "off"


@pytest.mark.parametrize("value", ["shadow", "SHADOW", " shadow "])
def test_gate_mode_accepts_shadow(monkeypatch, value):
    monkeypatch.setenv("ORCH_GATE_MODE", value)
    assert gate.gate_mode() == "shadow"


@pytest.mark.parametrize("value", ["", "enforce", "true", "shadows"])
def test_gate_mode_falls_back_to_off(monkeypatch, value):
    # 非法值一律 off：按错的模式跑比不跑更危险
    monkeypatch.setenv("ORCH_GATE_MODE", value)
    assert gate.gate_mode() == "off"


def test_task_is_verifiable_true_for_code_node():
    assert gate.task_is_verifiable(_task(_dag("plan_agent", "code_agent"))) is True


def test_task_is_verifiable_false_for_doc_only():
    assert gate.task_is_verifiable(_task(_dag("plan_agent", "doc_agent", "review_agent"))) is False


def test_task_is_verifiable_false_without_dag():
    assert gate.task_is_verifiable(_task(None)) is False


def test_task_is_verifiable_false_when_nodes_not_list():
    assert gate.task_is_verifiable(_task({"nodes": "code_agent"})) is False


def test_task_is_verifiable_skips_non_dict_nodes():
    assert gate.task_is_verifiable(_task({"nodes": ["code_agent", {"agent_type": "code_agent"}]})) is True


def test_shadow_decision_marks_low_gain_as_would_skip():
    # 可验证但首轮通过率已到 0.9667：救回收益 0.0333 抵不过多花的 0.111 调用成本
    record = gate.shadow_decision(_task(_dag("code_agent")), predicted_first_pass=0.9667)
    assert record["action"] == "single"
    assert record["would_skip_orchestration"] is True
    assert record["verifiable"] is True
    assert record["first_pass_source"].startswith("batch:")
    assert record["expected_gain"] < 0


def test_shadow_decision_orchestrates_when_failure_rate_is_high():
    record = gate.shadow_decision(_task(_dag("code_agent")), predicted_first_pass=0.6)
    assert record["action"] == "orchestrate"
    assert record["would_skip_orchestration"] is False


def test_shadow_decision_asks_for_signal_on_unverifiable_low_quality():
    record = gate.shadow_decision(_task(_dag("doc_agent")), predicted_first_pass=0.5)
    assert record["action"] == "verify_first"
    assert record["would_skip_orchestration"] is True


def test_record_returns_none_when_mode_off(monkeypatch, tmp_path):
    monkeypatch.delenv("ORCH_GATE_MODE", raising=False)
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    assert gate.record_gate_decision(_task(_dag("code_agent"))) is None
    assert not (tmp_path / "ledger.jsonl").exists()


def test_record_writes_one_json_line_in_shadow_mode(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("ORCH_GATE_MODE", "shadow")
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(ledger))
    record = gate.record_gate_decision(_task(_dag("code_agent")))
    assert record is not None
    assert record["mode"] == "shadow"
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    saved = json.loads(lines[0])
    assert saved["task_id"] == "task-1"
    assert saved["kind"] == "orchestration_gate"
    assert saved["action"] in {"single", "orchestrate", "verify_first"}


def test_record_falls_back_to_log_when_ledger_missing(monkeypatch, loguru_sink):
    monkeypatch.setenv("ORCH_GATE_MODE", "shadow")
    monkeypatch.delenv("PAYOFF_LEDGER_PATH", raising=False)
    record = gate.record_gate_decision(_task(_dag("code_agent")))
    assert record is not None
    assert any("编排准入影子记录" in line for line in loguru_sink)


def test_record_falls_back_to_log_when_append_fails(monkeypatch, tmp_path, loguru_sink):
    monkeypatch.setenv("ORCH_GATE_MODE", "shadow")
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(gate, "append_ledger", lambda *_args, **_kwargs: False)
    assert gate.record_gate_decision(_task(_dag("code_agent"))) is not None
    assert any("编排准入影子记录" in line for line in loguru_sink)


def test_record_accepts_precomputed_payload(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_GATE_MODE", "shadow")
    monkeypatch.setenv("PAYOFF_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    record = gate.record_gate_decision(_task(), payload={"kind": "orchestration_gate", "action": "single"})
    assert record["action"] == "single"
    assert record["mode"] == "shadow"


def test_record_swallows_bad_payload(monkeypatch):
    monkeypatch.setenv("ORCH_GATE_MODE", "shadow")
    # payload 不是映射时 dict() 会抛错，影子记录必须吞掉而不是冒泡到执行链路
    assert gate.record_gate_decision(_task(), payload=["not", "a", "mapping"]) is None
