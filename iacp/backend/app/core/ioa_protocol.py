"""
IoA (Internet of Agents) 通信协议模块。

定义了编排器与智能体之间的消息格式标准：
- Performative: 语用行为枚举 (REQUEST/INFORM/QUERY/REJECT 等)
- IoAEnvelope: 标准消息信封 Pydantic Schema (与 schemas/message.py 对齐)
- create_envelope / validate_envelope: 工厂函数 + 校验
"""
import uuid
from datetime import datetime, timezone
from enum import Enum

from app.schemas.message import IoAEnvelope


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
    # 执行期：节点失败后在群内求助，由成员自行决定是否接手
    REQUEST_HELP = "REQUEST_HELP"


def create_envelope(
    sender_id: str,
    receiver_id: str,
    session_id: str,
    performative: Performative,
    content: dict,
    in_reply_to: str | None = None,
    group_id: str | None = None,
    round_no: int | None = None,
    team_id: str | None = None,
    parent_task_id: str | None = None,
) -> dict:
    envelope = {
        "msg_id": str(uuid.uuid4()),
        "session_id": session_id,
        "sender_id": sender_id,
        "receiver_id": receiver_id,
        "performative": performative.value,
        "content": content,
        "in_reply_to": in_reply_to,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    # 群聊字段只在群消息里出现，保持执行期 REQUEST/INFORM 信封与旧版一致
    if group_id is not None:
        envelope["group_id"] = group_id
    if round_no is not None:
        envelope["round"] = round_no
    # 嵌套团队：子团队消息带 team_id + parent_task_id，回放时能还原团队层级
    if team_id is not None:
        envelope["team_id"] = team_id
    if parent_task_id is not None:
        envelope["parent_task_id"] = parent_task_id
    return envelope


def validate_envelope(data: dict) -> IoAEnvelope:
    """将原始 dict 校验为 IoAEnvelope Pydantic 模型。

    Args:
        data: create_envelope 返回的 dict，或从 HTTP body 解析

    Returns:
        校验后的 IoAEnvelope 实例

    Raises:
        pydantic.ValidationError: 字段不合法时抛出
    """
    return IoAEnvelope(**data)
