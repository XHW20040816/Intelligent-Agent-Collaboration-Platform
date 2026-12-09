from enum import Enum
from typing import Any

from pydantic import BaseModel


class Performative(str, Enum):
    REQUEST = "REQUEST"
    INFORM = "INFORM"
    QUERY = "QUERY"
    CONFIRM = "CONFIRM"
    REJECT = "REJECT"
    SUBSCRIBE = "SUBSCRIBE"
    PROPOSE = "PROPOSE"
    CANCEL = "CANCEL"
    # 集中式能力市场/组队：征集 → 投标 → 授标/落选
    CALL_FOR_PROPOSALS = "CALL_FOR_PROPOSALS"
    ACCEPT_PROPOSAL = "ACCEPT_PROPOSAL"
    REJECT_PROPOSAL = "REJECT_PROPOSAL"


class IoAEnvelope(BaseModel):
    msg_id: str
    session_id: str
    sender_id: str
    receiver_id: str
    performative: Performative
    content: dict[str, Any]
    in_reply_to: str | None = None
    timestamp: str


class SemanticContext(BaseModel):
    domain: str
    terms: dict[str, str]
    constraints: list[str]
    confidence: float
