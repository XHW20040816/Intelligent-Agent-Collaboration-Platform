"""成本计量与租户预算的持久化契约。

设计约束：
- **账本只追加**：每次模型调用写一行 ``llm_usage_records``，金额是调用当时的快照，
  改价表不会回算历史（审计要能复现"为什么这个月花了这么多"）。
- **预算是按主体的硬闸门**：``tenant_budgets.monthly_limit = 0`` 表示不限；大于 0
  时当月累计金额达到上限即拒绝新调用（见 ``services/usage_meter.check_budget``）。
- 账本按 ``owner_id`` 归属：Agent 的主人才是付费主体，任务发起人不是。
"""
from sqlalchemy import Boolean, Column, DateTime, Integer, Numeric, String

from app.models.base import Base, TimestampMixin


class LLMUsageRecord(Base, TimestampMixin):
    """一次模型调用的用量与金额快照。"""

    __tablename__ = "llm_usage_records"
    owner_id = Column(String(64), nullable=True, index=True)
    agent_id = Column(String(64), nullable=True, index=True)
    task_id = Column(String(64), nullable=True, index=True)
    model = Column(String(128), nullable=False, index=True)
    profile = Column(String(16), nullable=False, default="flash", server_default="flash")
    prompt_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    completion_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    total_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    # 金额（元）。Numeric 而不是 Float：累加账目不能有二进制浮点误差。
    amount = Column(Numeric(14, 6), nullable=False, default=0, server_default="0")
    # provider = 厂商回传 usage；estimate = 按字符估算（账本里必须能区分）
    source = Column(String(16), nullable=False, default="estimate", server_default="estimate")
    # 计费时点（UTC naive，与全库一致）；独立于 created_at 便于补记
    billed_at = Column(DateTime, nullable=True, index=True)


class TenantBudget(Base, TimestampMixin):
    """租户（``owner_id``）月度模型调用预算。"""

    __tablename__ = "tenant_budgets"
    owner_id = Column(String(64), unique=True, nullable=False, index=True)
    # 0 = 不限（只记账不拦），便于灰度：先看清成本，再决定限额
    monthly_limit = Column(Numeric(14, 6), nullable=False, default=0, server_default="0")
    currency = Column(String(8), nullable=False, default="CNY", server_default="CNY")
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    note = Column(String(200), nullable=True)
