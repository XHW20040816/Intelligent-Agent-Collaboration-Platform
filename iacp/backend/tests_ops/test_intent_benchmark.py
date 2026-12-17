"""意图评测脚本的行为测试。

评测脚本本身算错比没评测更糟：它会把"结构坏了"报成"结构合规"，或者把
fixtures 没覆盖的用例当成失败。这里的断言都围绕"判分口径"和"覆盖口径"展开。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "intent_benchmark.py"


def _load():
    if "intent_benchmark_mod" in sys.modules:
        return sys.modules["intent_benchmark_mod"]
    spec = importlib.util.spec_from_file_location("intent_benchmark_mod", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["intent_benchmark_mod"] = module
    return module


def _case(case_id="ie-01", intent_type="code_generation", min_subtasks=1,
          max_subtasks=6, must_include=("code_agent",), files=True, acceptance=True):
    return {
        "id": case_id,
        "user_input": "实现用户注册接口",
        "expect": {
            "intent_type": intent_type,
            "must_include": list(must_include),
            "min_subtasks": min_subtasks,
            "max_subtasks": max_subtasks,
            "requires_files": files,
            "requires_acceptance": acceptance,
        },
    }


def _parsed(**overrides):
    parsed = {
        "intent_type": "code_generation",
        "target_description": "注册接口",
        "requirements": ["返回 201"],
        "subtasks": [
            {
                "node_id": "1",
                "agent_type": "code_agent",
                "description": "实现注册接口",
                "dependencies": [],
                "files": ["app/api/users.py"],
                "priority": 5,
                "acceptance": ["返回 201"],
            }
        ],
    }
    parsed.update(overrides)
    return parsed


def _write_cases(tmp_path, lines):
    path = tmp_path / "cases.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_load_cases_validates_required_fields(tmp_path):
    bench = _load()
    good = _write_cases(
        tmp_path,
        [json.dumps(_case()), "", json.dumps(_case("ie-02"))],
    )
    cases = bench.load_cases(good)
    assert [c["id"] for c in cases] == ["ie-01", "ie-02"]

    broken = _write_cases(tmp_path, [json.dumps({"id": "x", "user_input": "u"})])
    with pytest.raises(ValueError):
        bench.load_cases(broken)

    no_expect = _write_cases(tmp_path, [json.dumps({"id": "x", "user_input": "u",
                                                    "expect": {"intent_type": "code_generation"}})])
    with pytest.raises(ValueError):
        bench.load_cases(no_expect)

    with pytest.raises(ValueError):
        bench.load_cases(_write_cases(tmp_path, ["{not json"]))

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        bench.load_cases(empty)


def test_load_fixtures_requires_object(tmp_path):
    bench = _load()
    bad = tmp_path / "f.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        bench.load_fixtures(bad)


def test_score_run_dimensions(monkeypatch):
    bench = _load()
    fake = types.ModuleType("app.pro.plan_audit")
    fake.audit_project_plan = lambda spec: {"passed": True, "issues": []}
    monkeypatch.setitem(sys.modules, "app.pro.plan_audit", fake)

    correct = bench.score_run(_case(), _parsed(project_spec={"file_tree": ["app/api/users.py"],
                                                             "entry_points": ["app/api/users.py"]}))
    assert correct == {
        "id": "ie-01",
        "intent_type": True,
        "subtasks": True,
        "structure": True,
        "executable": True,
        "errors": [],
    }

    # 少于必备条数 / 缺必备角色都算不通过
    assert bench.score_run(_case(min_subtasks=2), _parsed())["subtasks"] is False
    assert bench.score_run(_case(must_include=("test_agent",)), _parsed())["subtasks"] is False

    # 没有文件级规划时 executable 不计入（返回 None），而不是判失败
    bare = _parsed()
    bare["subtasks"][0]["files"] = []
    assert bench.score_run(_case(files=False), bare)["executable"] is None


def test_structure_errors_cover_each_rule():
    bench = _load()
    expect = _case()["expect"]
    assert bench._structure_errors(_parsed(), expect) == []
    assert bench._structure_errors({}, expect)
    errors = bench._structure_errors(
        {
            "target_description": "",
            "requirements": [],
            "subtasks": [
                {
                    "node_id": "1",
                    "agent_type": "code_agent",
                    "description": "",
                    "dependencies": ["9"],
                    "files": [],
                    "priority": 9,
                    "acceptance": [],
                }
            ],
        },
        expect,
    )
    for code in (
        "missing_target_description",
        "missing_requirements",
        "missing_description",
        "bad_priority",
        "missing_acceptance",
        "dangling_dependency",
        "missing_files",
    ):
        assert code in errors
    assert "no_subtasks" in bench._structure_errors({}, expect)


def test_stability_and_percentiles():
    bench = _load()
    one = _parsed()
    two = _parsed(subtasks=[
        {"node_id": "1", "agent_type": "test_agent", "description": "d",
         "priority": 3, "acceptance": ["a"], "files": ["t.py"]},
    ])
    assert bench.stability([one]) == 1.0
    assert bench.stability([one, one]) == 1.0
    assert bench.stability([one, two]) == 0.0
    assert bench._jaccard(set(), set()) == 1.0

    assert bench.bootstrap_ci([]) == [0.0, 0.0]
    assert bench.bootstrap_ci([True]) == [1.0, 1.0]
    ci = bench.bootstrap_ci([True, False, True, True])
    assert 0.0 <= ci[0] <= ci[1] <= 1.0
    assert ci == bench.bootstrap_ci([True, False, True, True])  # 固定 seed 可复现


def test_summarize_skips_executable_without_spec():
    bench = _load()
    scored = [
        {"id": "a", "intent_type": True, "subtasks": True, "structure": True,
         "executable": None, "errors": []},
        {"id": "b", "intent_type": False, "subtasks": False, "structure": False,
         "executable": True, "errors": ["x"]},
    ]
    dims = bench.summarize(scored, [1.0, 0.5])
    # n<3 时区间退化为点估计（Bootstrap 在极小样本上没有意义）
    assert dims["intent_type"] == {"rate": 0.5, "ci95": [0.5, 0.5], "n": 2, "skipped": 0}
    assert dims["executable"]["n"] == 1 and dims["executable"]["skipped"] == 1
    assert dims["stability"]["mean_jaccard"] == 0.75


def test_evaluate_skips_uncovered_cases():
    bench = _load()
    cases = [_case("ie-01"), _case("ie-02")]
    scored, stabilities, covered = bench.evaluate(cases, {"ie-01": [_parsed()]})
    assert covered == 1
    assert len(scored) == 1
    assert len(stabilities) == 1


def test_main_fixtures_writes_json(tmp_path, capsys, monkeypatch):
    bench = _load()
    cases = _write_cases(tmp_path, [json.dumps(_case())])
    fixtures = tmp_path / "fixtures.json"
    fixtures.write_text(json.dumps({"ie-01": [_parsed()]}), encoding="utf-8")
    out = tmp_path / "result.json"

    fake = types.ModuleType("app.pro.plan_audit")
    fake.audit_project_plan = lambda spec: {"passed": True, "issues": []}
    monkeypatch.setitem(sys.modules, "app.pro.plan_audit", fake)

    code = bench.main(["--cases", str(cases), "--fixtures", str(fixtures),
                       "--json-out", str(out)])
    assert code == 0
    printed = capsys.readouterr().out
    assert "标注集覆盖: 1/1" in printed and "intent_type" in printed
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["covered"] == 1 and payload["dimensions"]["intent_type"]["rate"] == 1.0
    assert payload["per_case"]["ie-01"]["intent_type"] == {"passed": 1, "n": 1}


def test_main_blocked_paths(tmp_path, capsys):
    bench = _load()
    cases = _write_cases(tmp_path, [json.dumps(_case())])
    assert bench.main(["--cases", str(cases)]) == 2
    assert bench.main(["--cases", str(cases), "--fixtures", "x", "--repeats", "0"]) == 2
    empty_fixtures = tmp_path / "empty.json"
    empty_fixtures.write_text("{}", encoding="utf-8")
    assert bench.main(["--cases", str(cases), "--fixtures", str(empty_fixtures)]) == 2
    assert "BLOCKED" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_run_live_collects_outputs_and_tolerates_errors(tmp_path, monkeypatch):
    bench = _load()
    calls = {"n": 0}

    fake_parser = types.ModuleType("app.core.intent_parser")

    async def _parse(text, db, owner_id=None, runtime_profile="flash"):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("model down")
        return _parsed()

    fake_parser.parse_intent = _parse

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    fake_db = types.ModuleType("app.db")
    fake_db.async_session = lambda: _Session()

    monkeypatch.setitem(sys.modules, "app.core.intent_parser", fake_parser)
    monkeypatch.setitem(sys.modules, "app.db", fake_db)

    runs = await bench.run_live([_case()], repeats=2, owner_id="u1", profile="flash")
    assert len(runs["ie-01"]) == 2
    assert runs["ie-01"][1] == {}


# ── 多模型模式 ──────────────────────────────────────────────────────────

def test_summarize_multi_isolates_models(monkeypatch):
    """每个模型必须独立打分，且一个模型失败不能污染另一个模型的结果。"""
    bench = _load()
    fake = types.ModuleType("app.pro.plan_audit")
    fake.audit_project_plan = lambda spec: {"passed": True, "issues": []}
    monkeypatch.setitem(sys.modules, "app.pro.plan_audit", fake)

    cases = [_case("ie-01"), _case("ie-02")]
    good = _parsed()
    bad = _parsed(intent_type="wrong_type", subtasks=[])
    per_model = {
        "model-a": {"ie-01": [good, good], "ie-02": [good, good]},
        "model-b": {"ie-01": [bad, bad], "ie-02": [bad, bad]},
    }
    summary = bench.summarize_multi(cases, per_model)

    assert [item["alias"] for item in summary["models"]] == ["model-a", "model-b"]
    rates_a = {dim: item["rate"] for dim, item in summary["models"][0]["dimensions"].items()
               if isinstance(item, dict) and "rate" in item}
    assert rates_a["intent_type"] == 1.0
    assert rates_a["structure"] == 1.0
    # model-a 全覆盖，model-b 全覆盖但结果全错；对比表不能把两者混在一起
    assert summary["comparison"]["intent_type"]["model-a"] == 1.0
    assert summary["comparison"]["intent_type"]["model-b"] == 0.0
    assert summary["comparison"]["stability"]["model-b"] == 1.0  # 自身重复仍稳定


def test_model_descriptor_never_leaks_key():
    bench = _load()
    config = types.SimpleNamespace(
        provider="deepseek", base_url="https://api.deepseek.com",
        model="deepseek-flash", api_format="openai_chat", api_key="sk-SECRET-SHOULD-NOT-LEAK",
    )
    item = {
        "alias": "flash", "agent_id": "abc", "agent_name": "DocAgent-01",
        "model": "deepseek-flash", "config": config,
    }
    descriptor = bench.model_descriptor(item)
    assert descriptor["model"] == "deepseek-flash"
    assert "api_key" not in descriptor
    assert "SECRET" not in json.dumps(descriptor, ensure_ascii=False)


def test_main_models_requires_live_and_excludes_fixtures(tmp_path, capsys):
    bench = _load()
    cases = _write_cases(tmp_path, [json.dumps(_case())])
    assert bench.main(["--cases", str(cases), "--models", "flash=deepseek-flash"]) == 2
    fixtures = tmp_path / "f.json"
    fixtures.write_text(json.dumps({"ie-01": [_parsed()]}), encoding="utf-8")
    assert bench.main(["--cases", str(cases), "--live", "--fixtures", str(fixtures),
                       "--models", "flash=deepseek-flash"]) == 2
    assert "BLOCKED" in capsys.readouterr().out


def test_main_multi_writes_comparison_json(tmp_path, capsys, monkeypatch):
    bench = _load()
    cases = _write_cases(tmp_path, [json.dumps(_case())])
    out = tmp_path / "multi.json"

    fake = types.ModuleType("app.pro.plan_audit")
    fake.audit_project_plan = lambda spec: {"passed": True, "issues": []}
    monkeypatch.setitem(sys.modules, "app.pro.plan_audit", fake)

    fake_cfg_a = object()
    fake_cfg_b = object()
    monkeypatch.setattr(bench, "resolve_model_specs", _async_return([
        {"alias": "flash", "agent_id": "a", "agent_name": "DocAgent-01",
         "model": "deepseek-flash", "config": fake_cfg_a},
        {"alias": "qwen", "agent_id": "b", "agent_name": "ReviewAgent-01",
         "model": "qwen-flash", "config": fake_cfg_b},
    ]))

    seen_configs = []

    async def _fake_run_live(case_list, repeats, owner_id, profile, model_config=None,
                            context_cache=None):
        seen_configs.append(model_config)
        return {"ie-01": [_parsed(
            intent_type="code_generation" if model_config is fake_cfg_a else "wrong"
        )]}

    monkeypatch.setattr(bench, "run_live", _fake_run_live)
    code = bench.main(["--cases", str(cases), "--live", "--repeats", "1",
                       "--models", "flash=deepseek-flash,qwen=qwen-flash",
                       "--json-out", str(out)])
    assert code == 0
    assert seen_configs == [fake_cfg_a, fake_cfg_b]  # 逐模型独立注入 config
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert len(payload["models"]) == 2
    assert payload["models_meta"][0]["model"] == "deepseek-flash"
    assert payload["comparison"]["intent_type"]["flash"] == 1.0
    assert payload["comparison"]["intent_type"]["qwen"] == 0.0
    assert any("人工抽检" in note for note in payload["notes"])
    printed = capsys.readouterr().out
    assert "flash" in printed and "qwen" in printed and "intent_type" in printed


def _async_return(value):
    """把常量包装成 async 可调用，供 monkeypatch 使用。"""
    async def _fn(*args, **kwargs):
        return value
    return _fn


@pytest.mark.asyncio
async def test_run_live_passes_model_config(monkeypatch):
    """显式 model_config 必须透传到 parse_intent，且不传时保持旧签名。"""
    bench = _load()
    fake_parser = types.ModuleType("app.core.intent_parser")
    captured = []

    async def _parse(text, db, owner_id=None, runtime_profile="flash", model_config=None):
        captured.append(model_config)
        return _parsed()

    fake_parser.parse_intent = _parse
    fake_parser.get_context_for_intent = _noop_context

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    fake_db = types.ModuleType("app.db")
    fake_db.async_session = lambda: _Session()

    monkeypatch.setitem(sys.modules, "app.core.intent_parser", fake_parser)
    monkeypatch.setitem(sys.modules, "app.db", fake_db)

    marker = object()
    await bench.run_live([_case()], repeats=1, owner_id="u1", profile="flash",
                         model_config=marker)
    assert captured == [marker]


async def _noop_context(*args, **kwargs):
    return ""


@pytest.mark.asyncio
async def test_run_live_context_cache_computed_once(monkeypatch):
    """传入 context_cache 时，同一输入的知识检索只做一次，且退出后恢复原函数。"""
    bench = _load()
    fake_parser = types.ModuleType("app.core.intent_parser")
    calls = []

    async def _context(text, db, owner_id=None, scope=None):
        calls.append(text)
        return "ctx"

    async def _parse(text, db, owner_id=None, runtime_profile="flash", model_config=None):
        await fake_parser.get_context_for_intent(text, db, owner_id=owner_id)
        return _parsed()

    fake_parser.parse_intent = _parse
    fake_parser.get_context_for_intent = _context

    class _Session:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    fake_db = types.ModuleType("app.db")
    fake_db.async_session = lambda: _Session()

    monkeypatch.setitem(sys.modules, "app.core.intent_parser", fake_parser)
    monkeypatch.setitem(sys.modules, "app.db", fake_db)

    cache = {}
    cases = [_case("ie-01"), _case("ie-02")]
    await bench.run_live(cases, repeats=2, owner_id="", profile="flash", context_cache=cache)
    # 上面两条用例 user_input 相同，缓存后只检索 1 次
    assert calls == ["实现用户注册接口"]
    assert len(cache) == 1
    assert fake_parser.get_context_for_intent is _context  # 函数已还原
