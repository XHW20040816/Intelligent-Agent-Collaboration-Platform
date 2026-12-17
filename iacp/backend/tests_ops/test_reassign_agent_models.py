"""内置智能体模型重分配脚本的单元测试（纯函数，不依赖真实数据库）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "reassign_agent_models.py"


def _load():
    if _SCRIPT.stem in sys.modules:
        return sys.modules[_SCRIPT.stem]
    spec = importlib.util.spec_from_file_location(_SCRIPT.stem, _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_SCRIPT.stem] = module
    spec.loader.exec_module(module)
    return module


def _agent(aid, name, role, model, key="k", prefix="pref", base="https://x", owner=None, created="2026-01-01", status="offline"):
    return {
        "id": aid,
        "name": name,
        "type": role,
        "owner_id": owner,
        "model": model,
        "api_key_hash": key,
        "api_key_prefix": prefix,
        "base_url": base,
        "api_format": "openai_chat",
        "status": status,
        "created_at": created,
    }


def _baseline_agents():
    """内置 5 角色齐备、密钥完整的稳定态；test 用 flash（待切），无淘汰实例。"""
    return [
        _agent("a1", "CodeAgent-01", "code_agent", "deepseek-v4-pro", key="K-pro", prefix="f406", base="https://api.deepseek.com", created="2026-01-01"),
        _agent("a2", "ReviewAgent-01", "review_agent", "qwen-flash-2025-07-28", key="K-qwen", prefix="Qchg", base="https://dashscope", created="2026-01-02"),
        _agent("a3", "DocAgent-01", "doc_agent", "deepseek-flash", key="K-flash", prefix="f406", base="https://api.deepseek.com", created="2026-01-03"),
        _agent("a4", "PlanAgent-01", "plan_agent", "mimo-v2.6-flash", key="K-mimo", prefix="5wxw", base="https://api.xiaomimimo.com", created="2026-01-04"),
        _agent("a5", "TestAgent-01", "test_agent", "deepseek-flash", key="K-flash", prefix="f406", base="https://api.deepseek.com", created="2026-01-05"),
    ]


def _fake_crypt():
    """可逆的加密桩，让测试不依赖真实 ENCRYPTION_KEY。"""
    return (
        lambda key: ("ENC:" + key, key[-4:]),
        lambda value: value[4:] if value.startswith("ENC:") else value,
    )


def _explicit_mimo():
    return {"mimo-v2.6-flash": "SK-MIMO-TEST"}


def test_plan_switches_worst_and_test_to_mimo():
    """plan 切最强、test 切 mimo 主力，其余保持；淘汰实例不参与分配。"""
    bench = _load()
    plan = bench.build_plan(
        _baseline_agents(), explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    changes = {c["name"]: c for c in plan["changes"]}
    assert set(changes) == {"PlanAgent-01", "TestAgent-01"}
    assert changes["PlanAgent-01"]["before"]["model"] == "mimo-v2.6-flash"
    assert changes["PlanAgent-01"]["after"]["model"] == "deepseek-v4-pro"
    assert changes["PlanAgent-01"]["donor"] == "CodeAgent-01"
    assert changes["TestAgent-01"]["before"]["model"] == "deepseek-flash"
    assert changes["TestAgent-01"]["after"]["model"] == "mimo-v2.6-flash"
    assert changes["TestAgent-01"]["donor"] == "env:MIMO_API_KEY"
    assert {u["name"] for u in plan["unchanged"]} == {
        "CodeAgent-01", "ReviewAgent-01", "DocAgent-01"
    }


def test_plan_copies_full_credential_bundle():
    bench = _load()
    plan = bench.build_plan(
        _baseline_agents(), explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    plan_change = next(c for c in plan["changes"] if c["name"] == "PlanAgent-01")
    assert plan_change["_set"] == {
        "model": "deepseek-v4-pro",
        "api_key_hash": "K-pro",
        "api_key_prefix": "f406",
        "base_url": "https://api.deepseek.com",
        "api_format": "openai_chat",
    }
    assert "K-mimo" not in json.dumps(plan_change, ensure_ascii=False)


def test_mimo_main_encrypts_explicit_key_bundle():
    """mimo 成为 test 角色目标后，明文 key 必须加密成套写入。"""
    bench = _load()
    plan = bench.build_plan(
        _baseline_agents(), explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    entry = next(c for c in plan["changes"] if c["name"] == "TestAgent-01")
    assert entry["_set"] == {
        "model": "mimo-v2.6-flash",
        "api_key_hash": "ENC:SK-MIMO-TEST",
        "api_key_prefix": "TEST",
        "base_url": "https://api.xiaomimimo.com/v1",
        "api_format": "openai_chat",
    }


def test_plan_skips_private_and_non_builtin_agents():
    bench = _load()
    agents = _baseline_agents()
    agents.append(_agent("p1", "MyPrivate", "code_agent", "gpt-4o", owner="u-1"))
    agents.append(_agent("p2", "probe-agent", "code", "gpt-4o-mini"))
    plan = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    skipped = {s["name"]: s["reason"] for s in plan["skipped"]}
    assert skipped["MyPrivate"] == "私有智能体"
    assert skipped["probe-agent"] == "非内置角色"
    assert {c["name"] for c in plan["changes"]} <= {
        "PlanAgent-01", "TestAgent-01"
    }


def test_retire_agent_is_planned_and_excluded():
    """TestAgent-02 进入淘汰列表、不参与分配，也不会成为凭据捐赠源。"""
    bench = _load()
    agents = _baseline_agents()
    agents.append(
        _agent(
            "a6", "TestAgent-02", "test_agent", "mimo-v2.6-flash",
            key="K-retire", prefix="5wxw", base="https://api.xiaomimimo.com",
            created="2026-01-06",
        )
    )
    plan = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    assert len(plan["retirements"]) == 1
    ret = plan["retirements"][0]
    assert ret["name"] == "TestAgent-02"
    assert ret["model"] == "mimo-v2.6-flash"
    # 淘汰者不得作为 mimo 的捐赠源（否则密钥来自即将删除的实例）
    assert "TestAgent-02" not in {c["donor"] for c in plan["changes"]}
    assert next(c for c in plan["changes"] if c["name"] == "TestAgent-01")["donor"] == "env:MIMO_API_KEY"
    skip_reasons = {s["name"]: s["reason"] for s in plan["skipped"]}
    assert skip_reasons.get("TestAgent-02") == "淘汰实例"


def test_retire_online_agent_blocks_plan():
    """在线的淘汰实例必须在生成计划阶段就阻断，避免半吊子写入。"""
    bench = _load()
    agents = _baseline_agents()
    agents.append(
        _agent("a6", "TestAgent-02", "test_agent", "mimo-v2.6-flash", status="online")
    )
    with pytest.raises(ValueError, match="仍在线"):
        bench.build_plan(agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt())


def test_plan_is_idempotent():
    bench = _load()
    agents = _baseline_agents()
    cred = {
        "deepseek-v4-pro": ("K-pro", "f406", "https://api.deepseek.com"),
        "deepseek-flash": ("K-flash", "f406", "https://api.deepseek.com"),
        "qwen-flash-2025-07-28": ("K-qwen", "Qchg", "https://dashscope"),
        "mimo-v2.6-flash": ("ENC:SK-MIMO-TEST", "TEST", "https://api.xiaomimimo.com/v1"),
    }
    for a in agents:
        model = bench.ROLE_MODEL_PLAN[a["type"]]
        key, prefix, base = cred[model]
        a.update(model=model, api_key_hash=key, api_key_prefix=prefix, base_url=base)
    plan = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    assert plan["changes"] == []
    assert len(plan["unchanged"]) == 5


def test_plan_raises_when_donor_missing():
    bench = _load()
    agents = _baseline_agents()
    agents = [a for a in agents if a["name"] != "CodeAgent-01"]
    with pytest.raises(ValueError, match="deepseek-v4-pro"):
        bench.build_plan(agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt())


def test_missing_mimo_credential_blocks_when_needed():
    """库内无 mimo 凭据且未提供明文 key 时，明确阻断而不是静默跳过。"""
    bench = _load()
    with pytest.raises(ValueError, match="mimo-v2.6-flash"):
        bench.build_plan(_baseline_agents())


def test_public_plan_strips_internal_and_credentials():
    bench = _load()
    agents = _baseline_agents()
    agents.append(
        _agent("a6", "TestAgent-02", "test_agent", "mimo-v2.6-flash", key="K-retire")
    )
    plan = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    public = bench._public_plan(plan)
    text = json.dumps(public, ensure_ascii=False)
    assert all("_set" not in c for c in public["changes"])
    assert "api_key_hash" not in text
    assert "SK-MIMO-TEST" not in text
    assert "ENC:SK-MIMO-TEST" not in text
    assert "K-retire" not in text
    assert "retirements" in public
    assert public["retirements"][0]["name"] == "TestAgent-02"


def test_snapshot_never_contains_key_hash():
    bench = _load()
    snap = bench._snapshot(_agent("x", "N", "code_agent", "m", key="SUPER_SECRET"))
    assert "SUPER_SECRET" not in json.dumps(snap, ensure_ascii=False)
    assert snap["has_key"] is True


def test_assignment_matches_required_layout():
    """分配表必须让 4 个模型全部落点，且 mimo 是 test_agent 唯一目标。"""
    bench = _load()
    assert bench.ROLE_MODEL_PLAN == {
        "plan_agent": "deepseek-v4-pro",
        "code_agent": "deepseek-v4-pro",
        "test_agent": "mimo-v2.6-flash",
        "review_agent": "qwen-flash-2025-07-28",
        "doc_agent": "deepseek-flash",
    }
    assert bench.INSTANCE_MODEL_PLAN == {}
    assert bench.RETIRE_AGENTS == ("TestAgent-02",)
    assert set(bench.ROLE_MODEL_PLAN.values()) == {
        "deepseek-v4-pro", "deepseek-flash", "qwen-flash-2025-07-28", "mimo-v2.6-flash"
    }


def test_explicit_mimo_key_is_idempotent():
    """同一明文 key 重复执行不产生变更（对比解密后的明文，而非密文）。"""
    bench = _load()
    agents = _baseline_agents()
    first = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    for change in first["changes"]:
        target = next(a for a in agents if a["id"] == change["id"])
        target.update(change["_set"])
    second = bench.build_plan(
        agents, explicit_keys=_explicit_mimo(), crypt=_fake_crypt()
    )
    assert first["changes"]
    assert second["changes"] == []
    assert len(second["unchanged"]) == 5
