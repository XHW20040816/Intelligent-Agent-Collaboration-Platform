"""
TestAgent-02 — pytest 方向的测试智能体。

与 TestAgent-01 同类型；能力只声明 Python 单元测试，用来制造同类型多实例。

环境变量与 TestAgent-01 相同（PLATFORM_URL / AGENT_NAME / AGENT_TYPE / AGENT_PORT）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="test_agent",
    agent_name="TestAgent-02",
    port=8013,
    capabilities=[
        {
            "name": "test_generation",
            "description": "Write pytest unit tests and fixtures for Python code",
            "language": "python",
            "framework": "pytest",
            "tags": ["python", "pytest", "unit-test", "fixture", "testing"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
    ],
    description="Python pytest generation agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
