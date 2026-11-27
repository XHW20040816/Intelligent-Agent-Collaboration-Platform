"""
CodeAgent — 代码生成智能体，自动注册到平台。

环境变量:
    PLATFORM_URL     - 平台后端地址 (默认 http://localhost:8000/api/v1)
    AGENT_NAME       - Agent 名称 (默认 CodeAgent-01)
    AGENT_TYPE       - Agent 类型 (默认 code_agent)
    AGENT_PORT       - Agent 监听端口 (默认 8001)
    AGENT_ENDPOINT   - Agent 自身地址 (默认 http://localhost:{AGENT_PORT})
    AGENT_TOKEN      - 共享注册令牌（首次注册用；注册后由平台下发专属令牌）

注意：api_key/model 不在 Agent 侧配置，由用户通过前端 API 注册时填写。
编排器执行任务时会自动解密并传入 Agent。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="code_agent",
    agent_name="CodeAgent-01",
    port=8001,
    capabilities=[
        {
            "name": "code_generation",
            "description": "Generate production-ready Python/TypeScript code",
            "language": "python",
            "framework": "fastapi",
            "tags": ["python", "fastapi", "backend", "api"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
        {
            "name": "code_generation",
            "description": "Generate React TypeScript components",
            "language": "typescript",
            "framework": "react",
            "tags": ["typescript", "react", "frontend"],
            "input_schema": {"description": "string"},
            "output_schema": {"code": "string", "language": "string"},
        },
    ],
    description="Code generation agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
