"""
ReviewAgent-02 — 安全方向审查的智能体。

与 ReviewAgent-01 同类型；能力侧重输入校验、注入与越权等安全问题。

环境变量与 ReviewAgent-01 相同（PLATFORM_URL / AGENT_NAME / AGENT_TYPE / AGENT_PORT）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from shared.bootstrap import AgentSpec, run_agent

SPEC = AgentSpec(
    agent_type="review_agent",
    agent_name="ReviewAgent-02",
    port=8015,
    capabilities=[
        {
            "name": "code_review",
            "description": "Review code for security issues: injection, input validation, access control",
            "language": "",
            "framework": "",
            "tags": ["security", "review", "injection", "validation", "access-control"],
            "input_schema": {"description": "string"},
            "output_schema": {"review": "string"},
        },
    ],
    description="Security-focused code review agent",
)

if __name__ == "__main__":
    run_agent(SPEC)
