from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from app.schemas.message import SemanticContext


class IntentType(str, Enum):
    CODE_GENERATION = "code_generation"
    CODE_REVIEW = "code_review"
    TEST_GENERATION = "test_generation"
    DOC_GENERATION = "doc_generation"
    FULL_CYCLE = "full_cycle"


class ParsedIntent(BaseModel):
    intent_type: str
    target_description: str
    requirements: list[str]
    constraints: dict = {}
    subtasks: list[dict] = []
    confidence: float
    semantic_context: Optional[SemanticContext] = None


class IntentCreate(BaseModel):
    user_input: str = Field(min_length=1, max_length=20000)
    project_id: Optional[str] = None
    new_project_name: Optional[str] = Field(default=None, max_length=100)


class IntentResponse(BaseModel):
    id: str
    user_input: str
    parsed: Optional[ParsedIntent] = None
    semantic_context: Optional[SemanticContext] = None
    project_id: Optional[str] = None
    status: str
    created_at: str
