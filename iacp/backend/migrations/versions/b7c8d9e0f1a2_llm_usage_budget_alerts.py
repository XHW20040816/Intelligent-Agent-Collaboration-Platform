"""成本账本 / 租户预算 / 告警规则与事件。

四张新表，对应只有"指标"没有"机制"的缺口：

- ``llm_usage_records``：每次模型调用的 token 与金额快照（账本只追加，改价不回算）；
- ``tenant_budgets``：按 ``owner_id`` 的月度硬配额（0 = 只记账不拦）；
- ``alert_rules``：阈值规则是数据，改阈值不用发版；
- ``alert_events``：真正投递出去的告警留痕，含成功投递的通道数。

均为新增表，不改动既有表结构，回滚只需 drop。

Revision ID: b7c8d9e0f1a2
Revises: f7a8b9c0d1e2
Create Date: 2026-12-13
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b7c8d9e0f1a2"
down_revision: str | None = "f7a8b9c0d1e2"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "llm_usage_records",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("owner_id", sa.String(64), nullable=True),
        sa.Column("agent_id", sa.String(64), nullable=True),
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("profile", sa.String(16), nullable=False, server_default="flash"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("amount", sa.Numeric(14, 6), nullable=False, server_default="0"),
        sa.Column("source", sa.String(16), nullable=False, server_default="estimate"),
        sa.Column("billed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_llm_usage_records_owner_id", "llm_usage_records", ["owner_id"])
    op.create_index("ix_llm_usage_records_agent_id", "llm_usage_records", ["agent_id"])
    op.create_index("ix_llm_usage_records_task_id", "llm_usage_records", ["task_id"])
    op.create_index("ix_llm_usage_records_model", "llm_usage_records", ["model"])
    op.create_index("ix_llm_usage_records_billed_at", "llm_usage_records", ["billed_at"])

    op.create_table(
        "tenant_budgets",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("owner_id", sa.String(64), nullable=False, unique=True),
        sa.Column("monthly_limit", sa.Numeric(14, 6), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(8), nullable=False, server_default="CNY"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("note", sa.String(200), nullable=True),
    )
    op.create_index("ix_tenant_budgets_owner_id", "tenant_budgets", ["owner_id"])

    op.create_table(
        "alert_rules",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("name", sa.String(128), nullable=False, unique=True),
        sa.Column("metric", sa.String(128), nullable=False),
        sa.Column("comparator", sa.String(8), nullable=False, server_default=">"),
        sa.Column("threshold", sa.Float(), nullable=False, server_default="0"),
        sa.Column("severity", sa.String(16), nullable=False, server_default="warning"),
        sa.Column("channels", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("on_call", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False, server_default="1800"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("note", sa.String(200), nullable=True),
    )
    op.create_index("ix_alert_rules_name", "alert_rules", ["name"])

    op.create_table(
        "alert_events",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("rule_name", sa.String(128), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False, server_default="warning"),
        sa.Column("metric", sa.String(128), nullable=False, server_default=""),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("threshold", sa.Float(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="firing"),
        sa.Column("notified", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("detail", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("fired_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_alert_events_rule_name", "alert_events", ["rule_name"])
    op.create_index("ix_alert_events_fired_at", "alert_events", ["fired_at"])


def downgrade() -> None:
    op.drop_index("ix_alert_events_fired_at", table_name="alert_events")
    op.drop_index("ix_alert_events_rule_name", table_name="alert_events")
    op.drop_table("alert_events")
    op.drop_index("ix_alert_rules_name", table_name="alert_rules")
    op.drop_table("alert_rules")
    op.drop_index("ix_tenant_budgets_owner_id", table_name="tenant_budgets")
    op.drop_table("tenant_budgets")
    op.drop_index("ix_llm_usage_records_billed_at", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_model", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_task_id", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_agent_id", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_owner_id", table_name="llm_usage_records")
    op.drop_table("llm_usage_records")
