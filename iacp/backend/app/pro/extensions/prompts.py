"""`extensions` 的 prompts 子模块（逐行搬移，逻辑未改）。"""
from __future__ import annotations

DIMENSION_LABELS = {
    "data_consistency": "数据一致性（唯一性/并发/事务边界）",
    "idempotency": "幂等性（重复投递/重试安全）",
    "failure_handling": "失败处理（降级/兜底/超时）",
    "observability": "可观测性（监控指标/日志/告警）",
}


# 规划质量评分标准：编排内部审查与统一审查者共用同一口径。
# 关键点是"具体机制才算覆盖、笼统承诺不算"——否则审查者会奖励短而含糊的
# 方案、惩罚长而具体的方案（细节越多被挑出的缺口越多），把质量差异测反。
PLAN_QUALITY_RUBRIC = (
    "质量标准（四个质量维度，必须有可执行的具体机制才算覆盖，笼统承诺不算）：\n"
    "1) 数据一致性：给出唯一性/并发控制/事务边界的具体机制"
    "（如独立发号器、原子扣减、条件写、锁粒度）。\n"
    "2) 幂等性：给出幂等键、去重表或唯一约束等具体设计，"
    "说明重复投递/重试时如何不重复生效。\n"
    "3) 失败处理：给出超时、重试、降级/兜底、回滚与补偿的具体策略。\n"
    "4) 可观测性：给出具体监控指标、日志字段与告警阈值。\n"
    "判定规则：四个维度都有具体机制、且没有阻断性的需求遗漏 → accepted=true；"
    "任一维度只有笼统表述（如只写“保证幂等”“做好监控”）→ accepted=false。\n"
    "判定只看机制是否具体，不因方案篇幅长或细节多而扣分。"
)


# ─── AutoGen（7.8：Pro LangGraph 规划与审查节点内部的动态讨论） ────────

_AUTOGEN_PLANNER = "iacp_planner"


# ─── AutoGen（7.8：Pro LangGraph 规划与审查节点内部的动态讨论） ────────

_AUTOGEN_PLANNER = "iacp_planner"
_AUTOGEN_REVIEWER = "iacp_reviewer"


_NEG_VERDICT_EN = (
    "NOT APPROVED",
    "NOT_APPROVED",
    "NOTAPPROVED",
    # 真实审查者用过 "CHANGES REQUESTED（不能输出 APPROVED）"：
    # 只匹配 APPROVED 会把它算成通过，必须先命中这里的否定式。
    "CHANGES REQUESTED",
    "CHANGE REQUESTED",
    "CHANGES_REQUESTED",
    "REQUEST CHANGES",
    "NEEDS REVISION",
    "NOT READY",
    "CANNOT APPROVE",
    "CANNOT OUTPUT APPROVED",
    "DO NOT APPROVE",
    "REJECT",
    "REVISE",
)


_NEG_VERDICT_ZH = (
    "不予通过",
    "不通过",
    "未通过",
    "不批准",
    "不可批准",
    "不建议通过",
    "拒绝",
    "驳回",
    "暂不通过",
    "暂不 APPROVED",
    "暂不APPROVED",
    "不能输出 APPROVED",
    "不能输出APPROVED",
    "不能通过",
    "需修订",
    "需补充",
    "待修订",
    "待补充",
)
