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
    # IM 群聊式动态成团：建群 → 表态 → 协商 → 定团
    GROUP_CREATE = "GROUP_CREATE"
    GROUP_INVITE = "GROUP_INVITE"
    JOIN = "JOIN"
    DECLINE = "DECLINE"
    LEAVE = "LEAVE"
    CHAT = "CHAT"
    COMMIT = "COMMIT"
    REQUEST_HELP = "REQUEST_HELP"


class IoAEnvelope(BaseModel):
    msg_id: str
    session_id: str
    sender_id: str
    receiver_id: str
    performative: Performative
    content: dict[str, Any]
    in_reply_to: str | None = None
    timestamp: str
    # 群聊消息专有：所属群与发言轮次；执行期信封不带这两个字段
    group_id: str | None = None
    round: int | None = None
    # 嵌套团队：子团队消息带上所属团队与父任务，便于把"团队里的团队"回放成树。
    # 本平台只在**进程内**使用（跨组织互操作未实现），字段存在不等于能力存在。
    team_id: str | None = None
    parent_task_id: str | None = None


class SemanticContext(BaseModel):
    domain: str
    terms: dict[str, str]
    constraints: list[str]
    confidence: float
