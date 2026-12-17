"""
DocAgent — 文档生成智能体，自动注册到平台。

环境变量:
    PLATFORM_URL     - 平台后端地址 (默认 http://localhost:8000/api/v1)
    AGENT_NAME       - Agent 名称 (默认 DocAgent-01)
    AGENT_TYPE       - Agent 类型 (默认 doc_agent)
    AGENT_PORT       - Agent 监听端口 (默认 8004)
    AGENT_ENDPOINT   - Agent 自身地址 (默认 http://localhost:{AGENT_PORT})
    AGENT_TOKEN      - 共享注册令牌（首次注册用；注册后由平台下发专属令牌）

注意：api_key 不在 Agent 侧配置，由用户通过 API 注册时填写。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="doc_agent",
    agent_name="DocAgent-01",
    port=8004,
    capabilities=[
        {
            "name": "doc_generation",
            "description": "Generate API documentation from code",
            "framework": "openapi",
            "tags": ["documentation", "openapi"],
            "input_schema": {"code": "string"},
            "output_schema": {"documentation": "string", "format": "string"},
        },
    ],
    description="Documentation generation agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
