"""告警规则与告警事件的持久化契约。

- ``alert_rules``：规则是**数据**而不是代码，值班人员调整阈值不需要发版；
  规则里的 ``metric`` 是 ``/ops/metrics`` 快照的点号路径（如
  ``outbox.by_status.pending``），``comparator`` 决定怎么比。
- ``alert_events``：每次真正投递出去的告警留一条事件；同一规则在冷却窗口内的
  重复命中不会产生新事件（去重在 ``services/alerting`` 用 Redis 做）。
- 告警是**旁路**：评估或投递失败绝不影响业务请求，失败只记日志与吞异常计数。
"""
from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Integer, String

from app.models.base import Base, TimestampMixin


class AlertRule(Base, TimestampMixin):
    """一条阈值规则。"""

    __tablename__ = "alert_rules"
    name = Column(String(128), unique=True, nullable=False, index=True)
    # 指标点号路径，取值来自 /ops/metrics 的快照
    metric = Column(String(128), nullable=False)
    # > >= < <= == !=
    comparator = Column(String(8), nullable=False, default=">", server_default=">")
    threshold = Column(Float, nullable=False, default=0.0, server_default="0")
    # info / warning / critical
    severity = Column(String(16), nullable=False, default="warning", server_default="warning")
    # ["email", "webhook"]，按顺序投递
    channels = Column(JSON, nullable=False, default=list)
    # 值班接收方：email 通道放邮箱，webhook 通道放 URL
    on_call = Column(JSON, nullable=False, default=list)
    # 同一规则的静默窗口（秒）：窗口内重复命中只留首次事件
    cooldown_seconds = Column(Integer, nullable=False, default=1800, server_default="1800")
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    note = Column(String(200), nullable=True)


class AlertEvent(Base, TimestampMixin):
    """一次已投递（或已判定 firing）的告警事件。"""

    __tablename__ = "alert_events"
    rule_name = Column(String(128), nullable=False, index=True)
    severity = Column(String(16), nullable=False, default="warning", server_default="warning")
    metric = Column(String(128), nullable=False, default="")
    value = Column(Float, nullable=True)
    threshold = Column(Float, nullable=True)
    # firing / suppressed（被冷却窗口压掉时不落库，保留该状态供手工登记）
    status = Column(String(16), nullable=False, default="firing", server_default="firing")
    # 成功投递的通道数（0 表示规则命中了但一个通道都没送出去）
    notified = Column(Integer, nullable=False, default=0, server_default="0")
    detail = Column(JSON, nullable=False, default=dict)
    fired_at = Column(DateTime, nullable=True, index=True)
