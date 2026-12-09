"""
CodeAgent-02 — 前端方向（TypeScript / React）的代码智能体。

与 CodeAgent-01（Python / FastAPI）同类型但能力不同：类型仍是 code_agent，
能力标签只声明前端。动态成团实验用它制造"同类型多实例、能力互补"的拓扑。

环境变量与 CodeAgent-01 相同（PLATFORM_URL / AGENT_NAME / AGENT_TYPE / AGENT_PORT）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="code_agent",
    agent_name="CodeAgent-02",
    port=8011,
    capabilities=[
        {
            "name": "code_generation",
            "description": "Generate React TypeScript components, hooks and frontend logic",
            "language": "typescript",
            "framework": "react",
            "tags": ["typescript", "react", "frontend", "component", "ui", "hook"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
    ],
    description="Frontend code generation agent (TypeScript / React)",
)

if __name__ == "__main__":
    run_agent(SPEC)
