"""
TestAgent — 测试生成智能体，自动注册到平台。

环境变量:
    PLATFORM_URL     - 平台后端地址 (默认 http://localhost:8000/api/v1)
    AGENT_NAME       - Agent 名称 (默认 TestAgent-01)
    AGENT_TYPE       - Agent 类型 (默认 test_agent)
    AGENT_PORT       - Agent 监听端口 (默认 8002)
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
    agent_type="test_agent",
    agent_name="TestAgent-01",
    port=8002,
    capabilities=[
        {
            "name": "test_generation",
            "description": "Generate unit tests",
            "language": "python",
            "framework": "pytest",
            "tags": ["python", "pytest", "testing"],
            "input_schema": {"code": "string"},
            "output_schema": {"tests": "string"},
        },
    ],
    description="Unit test generation agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
