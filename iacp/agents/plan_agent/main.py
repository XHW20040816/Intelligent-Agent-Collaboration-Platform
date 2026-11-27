"""
PlanAgent — 任务规划智能体，自动注册到平台。

负责将用户意图解析后的结构化需求进一步拆解为可执行的子任务 DAG，
输出节点列表（含 agent_type、description、dependencies），供编排器调度执行。

环境变量:
    PLATFORM_URL     - 平台后端地址 (默认 http://localhost:8000/api/v1)
    AGENT_NAME       - Agent 名称 (默认 PlanAgent-01)
    AGENT_TYPE       - Agent 类型 (默认 plan_agent)
    AGENT_PORT       - Agent 监听端口 (默认 8005)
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
    agent_type="plan_agent",
    agent_name="PlanAgent-01",
    port=8005,
    capabilities=[
        {
            "name": "task_decomposition",
            "description": "将用户需求拆解为可执行的子任务并构建 DAG 依赖图",
            "input_schema": {"requirement": "string", "context": "string"},
            "output_schema": {
                "subtasks": [
                    {
                        "node_id": "string",
                        "agent_type": "string",
                        "description": "string",
                        "dependencies": ["string"],
                    }
                ]
            },
        },
        {
            "name": "plan_optimization",
            "description": "分析并优化已有任务规划，调整依赖关系与执行顺序",
            "input_schema": {"current_plan": "object", "feedback": "string"},
            "output_schema": {"optimized_plan": "object", "changes": ["string"]},
        },
    ],
    description="Task planning agent — decomposes requirements into executable subtask DAGs",
)

if __name__ == "__main__":
    run_agent(SPEC)
