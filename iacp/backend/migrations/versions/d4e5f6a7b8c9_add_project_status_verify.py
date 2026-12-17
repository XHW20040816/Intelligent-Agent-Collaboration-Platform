"""project 产物状态：building / partial / ready / broken

在此之前，项目只有一个文件列表，没有"这批文件是怎么来的、完不完整"的信息：
任务失败时前面的节点白跑（产物只在整任务成功时提交），任务成功时也无法
说明"编译到底过没过"。

新增三列：
- status：产物状态机，前端据此显示"半成品/就绪/编译未通过"；
- status_detail：完成节点数、失败节点、失败原因、最近任务 ID；
- verify：最近一次沙箱验证结果（compile / import / run 各阶段）。

历史项目一律回填为 ready：它们的文件是完整提交过的，只缺验证记录。

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    existing = _columns("projects")
    if "status" not in existing:
        op.add_column(
            "projects",
            sa.Column("status", sa.String(), nullable=True, server_default="ready"),
        )
        op.create_index("ix_projects_status", "projects", ["status"])
    if "status_detail" not in existing:
        op.add_column("projects", sa.Column("status_detail", sa.JSON(), nullable=True))
    if "verify" not in existing:
        op.add_column("projects", sa.Column("verify", sa.JSON(), nullable=True))


def downgrade() -> None:
    existing = _columns("projects")
    if "verify" in existing:
        op.drop_column("projects", "verify")
    if "status_detail" in existing:
        op.drop_column("projects", "status_detail")
    if "status" in existing:
        try:
            op.drop_index("ix_projects_status", table_name="projects")
        except Exception:
            pass
        op.drop_column("projects", "status")
