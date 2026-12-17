"""
DocAgent-02 — 开发文档方向、且能读懂并改写简单 Python 脚本的文档智能体。

除文档能力外，额外声明 python / script 标签：简单的脚本类节点它也有能力承接，
用来在动态成团实验里制造"跨类型认领"的可能。是否认领由它自己在群聊里判断。

环境变量与 DocAgent-01 相同（PLATFORM_URL / AGENT_NAME / AGENT_TYPE / AGENT_PORT）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="doc_agent",
    agent_name="DocAgent-02",
    port=8014,
    capabilities=[
        {
            "name": "doc_generation",
            "description": "Write README, API usage guides and developer documentation",
            "language": "markdown",
            "framework": "",
            "tags": ["markdown", "readme", "documentation", "api-docs"],
            "input_schema": {"description": "string"},
            "output_schema": {"content": "string", "language": "string"},
        },
        {
            "name": "script_writing",
            "description": "Read Python code and write or adjust small standalone scripts",
            "language": "python",
            "framework": "",
            "tags": ["python", "script"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
    ],
    description="Developer documentation agent with basic Python script skills",
)

if __name__ == "__main__":
    run_agent(SPEC)
