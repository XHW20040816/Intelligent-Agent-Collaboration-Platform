from enum import Enum
from typing import Optional

from pydantic import BaseModel


class SubTaskStatus(str, Enum):
    PENDING = "pending"
    WAITING = "waiting"
    RUNNING = "running"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    HEALING = "healing"
    CANCELLED = "cancelled"


class DAGNode(BaseModel):
    node_id: str
    agent_type: str
    agent_id: Optional[str] = None
    description: str
    input_hint: str = ""
    dependencies: list[str] = []
    # 该节点负责创建/修改的项目文件（相对路径）。空列表表示规划未做文件级归属，
    # 执行引擎会退化为"模型自己决定文件名"的旧行为。
    files: list[str] = []
    # 显式优先级（1-5，5 最高）：拓扑层决定并行边界，层内按 priority 排序。
    priority: int = 3
    # 该节点的验收条件；随任务落库，并注入执行提示词供节点自检。
    acceptance: list[str] = []


class DAGEdge(BaseModel):
    source: str
    target: str
    data_type: str


class TaskDAG(BaseModel):
    nodes: list[DAGNode]
    edges: list[DAGEdge]
    # 项目级规划（语言/框架/文件清单/入口），执行时随任务落库，供落盘与校验使用
    project: dict = {}


class SubTaskResponse(BaseModel):
    id: str
    task_id: str
    agent_id: Optional[str] = None
    description: str
    status: SubTaskStatus
    dependencies: list[str]
    priority: int = 3
    acceptance: list[str] = []
    input: dict
    output: Optional[dict] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_message: Optional[str] = None


class TaskCreate(BaseModel):
    intent_id: str
    # 缺省 flash：旧客户端不传档位时保持原版行为
    runtime_profile: Optional[str] = None
    # central=集中式合同网（主线，缺省）；im_group=IoA 自由协商（仅对照实验，
    # 需后端开启 TEAM_EXPERIMENT_ENABLED）。模式随任务固化，执行期不再切换。
    team_mode: Optional[str] = None


class TaskResponse(BaseModel):
    id: str
    intent_id: str
    dag: TaskDAG
    subtasks: list[SubTaskResponse]
    status: str
    created_at: str
    runtime_profile: str = "flash"
    engine_version: str = "flash-dag-v1"
    execution_id: Optional[str] = None
    state_version: int = 0
