"""
CodeAgent-03 — Python 通用方向（脚本 / 命令行 / 数据处理）的代码智能体。

与 CodeAgent-01（Python / FastAPI 后端）同类型但能力不同：不声明 Web 框架，
擅长独立的 Python 脚本与命令行工具。

环境变量与 CodeAgent-01 相同（PLATFORM_URL / AGENT_NAME / AGENT_TYPE / AGENT_PORT）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="code_agent",
    agent_name="CodeAgent-03",
    port=8012,
    capabilities=[
        {
            "name": "code_generation",
            "description": "Write standalone Python scripts, CLI tools and data processing code",
            "language": "python",
            "framework": "argparse",
            "tags": ["python", "script", "cli", "command-line", "data", "json"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
    ],
    description="Python script / CLI code generation agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
