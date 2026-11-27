from pydantic import BaseModel
from enum import Enum
from typing import Optional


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


class DAGEdge(BaseModel):
    source: str
    target: str
    data_type: str


class TaskDAG(BaseModel):
    nodes: list[DAGNode]
    edges: list[DAGEdge]


class SubTaskResponse(BaseModel):
    id: str
    task_id: str
    agent_id: Optional[str] = None
    description: str
    status: SubTaskStatus
    dependencies: list[str]
    input: dict
    output: Optional[dict] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error_message: Optional[str] = None


class TaskCreate(BaseModel):
    intent_id: str


class TaskResponse(BaseModel):
    id: str
    intent_id: str
    dag: TaskDAG
    subtasks: list[SubTaskResponse]
    status: str
    created_at: str
