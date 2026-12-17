"""``iacp/agents/*/main.py`` 的十个部署入口。

每个入口只做两件事：声明自身 ``AgentSpec``、在 ``__main__`` 下启动。
这里用 ``runpy`` 以 ``__main__`` 身份执行真实文件，因此覆盖到入口本身
（包括 ``if __name__ == "__main__":`` 这一行），只把 ``run_agent`` 换成记录器，
避免真的去监听端口、连平台。
"""
from __future__ import annotations

import runpy
from pathlib import Path

import pytest
from shared import bootstrap

AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"

# (目录, 类型, 名称, 端口)：端口必须互不冲突，否则同机部署会有 Agent 起不来
EXPECTED = [
    ("code_agent", "code_agent", "CodeAgent-01", 8001),
    ("test_agent", "test_agent", "TestAgent-01", 8002),
    ("review_agent", "review_agent", "ReviewAgent-01", 8003),
    ("doc_agent", "doc_agent", "DocAgent-01", 8004),
    ("plan_agent", "plan_agent", "PlanAgent-01", 8005),
    ("code_agent_ts", "code_agent", "CodeAgent-02", 8011),
    ("code_agent_py", "code_agent", "CodeAgent-03", 8012),
    ("test_agent_pytest", "test_agent", "TestAgent-02", 8013),
    ("doc_agent_dev", "doc_agent", "DocAgent-02", 8014),
    ("review_agent_sec", "review_agent", "ReviewAgent-02", 8015),
]


def _run_entry(monkeypatch, directory: str) -> tuple[dict, list]:
    started: list[bootstrap.AgentSpec] = []
    monkeypatch.setattr(bootstrap, "run_agent", lambda spec: started.append(spec))

    module_globals = runpy.run_path(
        str(AGENTS_DIR / directory / "main.py"), run_name="__main__"
    )
    return module_globals, started


@pytest.mark.parametrize("directory, agent_type, agent_name, port", EXPECTED)
def test_entry_declares_spec_and_starts_server(
    monkeypatch, directory, agent_type, agent_name, port
):
    module_globals, started = _run_entry(monkeypatch, directory)

    spec = module_globals["SPEC"]
    assert (spec.agent_type, spec.agent_name, spec.port) == (agent_type, agent_name, port)
    # 入口自己调 run_agent：传错 SPEC 会让平台把 Agent 注册成别的类型
    assert started == [spec]


@pytest.mark.parametrize("directory, agent_type, agent_name, port", EXPECTED)
def test_entry_capabilities_are_registrable(monkeypatch, directory, agent_type, agent_name, port):
    module_globals, started = _run_entry(monkeypatch, directory)

    spec = module_globals["SPEC"]
    assert spec.capabilities, "没有声明能力的 Agent 永远不会被调度到"
    for capability in spec.capabilities:
        assert capability["name"], "能力必须有名字，平台按名字做匹配"
        assert capability.get("description"), "能力缺少描述，前端无从展示"
        assert capability.get("input_schema") and capability.get("output_schema")
    assert spec.description


def test_entry_ports_are_unique(monkeypatch):
    ports = {}
    for directory, _agent_type, _agent_name, _port in EXPECTED:
        module_globals, _started = _run_entry(monkeypatch, directory)
        ports[directory] = module_globals["SPEC"].port

    assert len(set(ports.values())) == len(ports), f"端口冲突: {ports}"


def test_agent_directories_with_entry_are_all_covered():
    on_disk = {
        child.name
        for child in AGENTS_DIR.iterdir()
        if child.is_dir() and (child / "main.py").is_file()
    }

    # 新增 Agent 目录却忘了纳入测试时，这条会失败，避免覆盖率口径悄悄漏项
    assert on_disk == {directory for directory, *_ in EXPECTED}


def test_entry_is_importable_without_starting_server(monkeypatch):
    import importlib.util

    started: list = []
    monkeypatch.setattr(bootstrap, "run_agent", lambda spec: started.append(spec))

    for directory, *_ in EXPECTED:
        path = AGENTS_DIR / directory / "main.py"
        spec = importlib.util.spec_from_file_location(f"agent_entry_{directory}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.SPEC.agent_name

    # 只有 python main.py 才启动服务；被测试/工具 import 时必须保持静默
    assert started == []
